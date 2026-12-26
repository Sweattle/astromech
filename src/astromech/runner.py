"""The Runner: runs a runbook start to finish and owns every safety step.

A runbook author declares stages and, for each, a handler that says three
things: what the world looks like now (`observe`), what it should look like
(`desired`), and how to make it so (`act`). Everything else is the Runner's job:

1. open (or re-open) the run record, pinning a new run to the fingerprint of
   the runbook's code (`Runbook.version`),
2. acquire the resource's lease and keep it alive on a background heartbeat,
   then refuse to go on if the runbook is no longer the code the run began with
   (unless an approver accepted the change with a repin),
3. walk the stages in order, skipping ones the ledger already shows COMPLETED,
4. stop at a gated stage that has no recorded approval (approvals are read from
   their own store, which the runner never writes),
5. refuse to resume a stage whose stored policy no longer matches the declared one,
6. record intent, then run the stage under the irreversible-op contract
   (`operations.run_operation`), checking the lease is still ours right before
   observing and right before acting,
7. write an audit record for every outcome, and keep the run record's state,
   current stage and last error up to date,
8. release the lease.

The audit trail is caught up, not just appended to. The ledger is written
before the audit record that describes it, and the two cannot be written
together. So if the audit store fails just after a stage has acted, the stage is
done but its record is missing. The Runner does not lose it. It stops with
INDETERMINATE ("audit write failed"). On the next run, before it skips a stage
the ledger shows as finished, it checks the trail for that stage's record and
writes it if it is missing, marked as recorded late. Approvals and intents are
caught up the same way. This needs an `AuditReader` (every durable store is one).

`act` may return None (a plain step that is finished when it returns) or a
`LongRunningOperation` (an Azure-style poller). A handler that returns pollers
must also implement `resume(ctx, continuation_token)` so a crashed run can
re-attach instead of re-issuing.

A handler may also call `ctx.record_output(StageOutput(...))` to put exit codes,
digests and a short piece of output on the stage's audit record, and may have a
`pinned_sources()` method naming files it runs, which are then pinned with the
runbook (`astromech.scripts.ScriptStage` does both).

Progress. Give the Runner a `progress` callback and it is told about each stage
as the run goes (`StageEvent`): started, completed, skipped (already done on an
earlier run), waiting for approval, failed, or stopped (outcome unknown). The
command line uses it to show a pipeline what is happening while a long stage
runs. A callback that raises is logged and ignored: progress never stops a run.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum, unique
from types import MappingProxyType
from typing import Callable, Protocol, runtime_checkable

from . import __version__
from .approvals import Approval, ApprovalLog, Repin
from .audit import AuditEmitter, AuditReader, StoredAuditRecord
from .clock import Clock
from .leasekeeper import LeaseCheckError, LeaseKeeper, LeaseLostError
from .ledger import FenceError, LedgerRecord, OperationLedger
from .locking import FencedLock, LockConflictError
from .models import (
    Parameter,
    OperationState,
    RunbookDefinition,
    Stage,
    UnknownStageError,
)
from .operations import (
    ARM_OPERATION,
    BadBusyAnswer,
    LongRunningOperation,
    OperationStatus,
    OperationWatch,
    PreIssuanceFailure,
    Progress,
    ProviderTerminalFailure,
    StillRunning,
    is_automation_job_url,
    run_operation,
    saved_operation_url,
)
from .runs import RunLog, RunRecord, RunState, describe_pause
from .versioning import (
    RunbookVersion,
    Source,
    describe_change,
    describe_version,
    runbook_version,
)

_log = logging.getLogger(__name__)

# Continuation tokens the Runner mints for plain (non-poller) steps. They are
# persisted like any LRO token, so a crash after `act` returned re-attaches to
# "already finished" instead of running `act` again.
_SYNC_DONE = "astromech:sync-done:"
_SYNC_FAILED = "astromech:sync-failed:"

# A third kind of token in that column is `operations.ARM_OPERATION`: the URL
# of a request Azure accepted, saved by `ctx.save_operation(url)`.

# Added to `after_state` of an audit record written on a later run because the
# first attempt to write it failed.
_LATE = "[recorded late: the first audit write failed]"


# --------------------------------------------------------------------------- #
# What a runbook author writes
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class StageOutput:
    """What a stage reports about its own work, for its audit record.

    `exit_codes` go to the record's `native_exit_codes`, `digests` to its
    `artifact_digests`, and `text` (keep it short) is added to its `after_state`.
    `nothing_to_do` says the stage wasn't needed this time, such as a second try
    after the first one worked. The panel leaves its light off and says it was skipped.
    `sent_back` says the stage did its job and turned the work down, so an earlier
    kind of stage has to be done again. The panel says that on its light.
    """

    exit_codes: tuple[int, ...] = ()
    digests: tuple[str, ...] = ()
    text: str | None = None
    nothing_to_do: bool = False
    sent_back: bool = False


# What such stages' audit records end with.
NOTHING_TO_DO = "(nothing to do)"
SENT_BACK = "(sent back)"


def _no_deadline() -> None:
    """Behind `ensure_lease_in_date` where there is no lease."""


def _ignore_output(output: StageOutput) -> None:
    return None


def _cannot_save(url: str) -> None:
    # The default for a StageContext built outside the Runner (a unit test of
    # a handler): there is no ledger to save to, so say so instead of silently
    # dropping the handle.
    raise RuntimeError("save_operation only works while the Runner runs the stage")


def _nothing_recorded(stage: str) -> tuple[str, ...]:
    # The default for a StageContext built outside the Runner: no audit trail.
    return ()


def _nothing_saved() -> str | None:
    # The default for a StageContext built outside the Runner: no ledger, so
    # nothing was ever saved.
    return None


@dataclass(frozen=True)
class StageContext:
    """What a stage handler is told about the step it is running."""

    runbook_id: str
    run_id: str
    resource_id: str
    stage: Stage
    parameters: Mapping[str, str]
    fencing_token: int
    _guard: Callable[[], None]
    _record: Callable[[StageOutput], None] = field(default=_ignore_output, repr=False)
    _save: Callable[[str], None] = field(default=_cannot_save, repr=False)
    _saved: Callable[[], str | None] = field(default=_nothing_saved, repr=False)
    _recorded: Callable[[str], tuple[str, ...]] = field(default=_nothing_recorded, repr=False)
    _in_date: Callable[[], None] = field(default=_no_deadline, repr=False)

    def ensure_lease(self) -> None:
        """Raise `LeaseLostError` if this worker no longer holds the lease, or
        `LeaseCheckError` if the store could not be asked.

        The Runner already checks before every observe and act; call this inside
        a long `act` between side effects of your own.
        """
        self._guard()

    def ensure_lease_in_date(self) -> None:
        """Raise `LeaseLostError` if the lease is known to be lost or is about to
        run out. Unlike `ensure_lease` it never waits for the store, so it tells
        you in time to stop work that is already under way. It is not enough to
        start something new on.
        """
        self._in_date()

    def record_output(self, output: StageOutput) -> None:
        """Attach `output` to this stage's audit record. A later call replaces
        an earlier one. Only kept for the run in progress: a stage finished by an
        earlier run has nothing to attach."""
        self._record(output)

    def save_operation(self, url: str) -> None:
        """Save the URL Azure gave for a request it has accepted (HTTP 202).

        Call this inside `act`, straight after Azure accepts the request and
        BEFORE waiting for it to finish. `url` is the Azure-AsyncOperation
        header of the answer (or Location if there is no such header). It is
        written to the ledger at once, under the lease, so if this worker dies
        during the wait the ledger still shows that the request landed and
        where to ask about it.

        After saving, `act` may wait for Azure itself, or simply return and
        leave the waiting to the Runner. The Runner then asks the URL (if the
        handler has `operation_status`) or the handler's `busy` check until
        Azure finishes, and a run that runs out of time ends "paused": running
        the same run id again carries on waiting.

        The URL is only stored in the ledger. It is not copied to the log or
        the audit trail, since Azure may put a signature in it.

        Raises:
            ValueError: If `url` is not an https URL.
            LeaseLostError: If this worker no longer holds the lease.
        """
        # Check the shape before anything is written: a blank or relative
        # value could never be asked about later, so refuse it now, while the
        # stage's author can still see the mistake.
        text = url.strip() if isinstance(url, str) else ""
        if not text.lower().startswith("https://") or any(c.isspace() for c in text):
            raise ValueError(
                "save_operation needs the https URL from the Azure-AsyncOperation "
                "or Location header")
        self._save(text)

    def saved_operation(self) -> str | None:
        """The URL this stage saved with `save_operation` on an earlier try of
        the same attempt, or None.

        A reversible stage is tried again when how its earlier try went could
        not be found out. A stage whose `act` starts something Azure keeps
        (an Automation job, say) uses this to reconnect to it, instead of
        starting a second one. The value is read fresh from the ledger.
        """
        return self._saved()

    def recorded(self, stage: str) -> tuple[str, ...]:
        """The digests an earlier stage of this run gave to `record_output`, read
        from the audit trail. Use it to check that a file is still the one that
        stage left. Empty if the stage hasn't completed, gave none, or there is no
        trail to read, so treat empty as a mismatch."""
        return self._recorded(stage)


def _recorded_by(
    reader: AuditReader | None, run: RunRecord,
) -> Callable[[str], tuple[str, ...]]:
    """What is behind ctx.recorded."""
    def recorded(stage: str) -> tuple[str, ...]:
        rows = reader.read_run(run.runbook_id, run.run_id) if reader is not None else []
        for row in reversed(rows):
            record = row.record
            if (record.action == "stage-completed" and record.stage is not None
                    and record.stage.value == stage):
                return tuple(record.artifact_digests)
        return ()

    return recorded


class StageHandler(Protocol):
    """The code behind one stage."""

    def observe(self, ctx: StageContext) -> str:
        """Read the world and describe the current state as a string."""
        ...

    def desired(self, ctx: StageContext) -> str | None:
        """The state `observe` should report once the stage is done.

        Return None only when nothing observable tells "done" from "not done";
        the stage then runs at most once and its own result is the only evidence.
        """
        ...

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        """Make it so. Return None when finished, or a poller to wait on.

        Raise `PreIssuanceFailure` if the request was provably rejected before
        anything started (safe to retry), or `ProviderTerminalFailure` if it was
        definitively rejected. Any other exception leaves the step's outcome
        unknown: a reversible stage is retried on the next run, an irreversible
        one waits for an operator.
        """
        ...


@runtime_checkable
class ResumableStage(StageHandler, Protocol):
    """A handler whose `act` returns pollers, and that can re-attach to one."""

    def resume(self, ctx: StageContext, continuation_token: str) -> LongRunningOperation:
        """Rehydrate the poller for `continuation_token` (never re-issue)."""
        ...


@runtime_checkable
class PollsOperation(StageHandler, Protocol):
    """A handler that can ask Azure about a URL it saved with `save_operation`."""

    def operation_status(self, ctx: StageContext, url: str) -> OperationStatus:
        """GET `url` with the handler's own Azure sign-in and say how the
        operation is getting on. `operations.arm_operation_status(status_code,
        body)` reads Azure's answer for you."""
        ...


@runtime_checkable
class BusyCheck(StageHandler, Protocol):
    """A handler that can tell whether its resource is in the middle of a change.

    This is the fallback for a stage that was started and left no operation
    URL behind (an `az` script never shows one, and a worker can die between
    sending the request and saving the URL). The check only reads. For a
    Cosmos DB account it is "is provisioningState something other than
    Succeeded?".
    """

    def busy(self, ctx: StageContext) -> bool | None:
        """True while the resource is mid-change, False once it has settled,
        None if this handler has no way to tell."""
        ...


def stage_busy(handler: StageHandler, ctx: StageContext) -> bool | None:
    """Ask `handler` whether its resource is mid-change.

    Returns True (still changing), False (settled) or None (the handler cannot
    tell, either because it has no `busy` method or because that returned None).
    """
    # Most handlers have no busy check at all: that is "cannot tell", not "idle".
    if not isinstance(handler, BusyCheck):
        return None
    answer = handler.busy(ctx)
    # Be strict about the answer. A handler that returns "False" (a string) or
    # 0 by mistake would otherwise be read the wrong way round, and this
    # answer decides whether a run keeps waiting.
    if answer is not None and not isinstance(answer, bool):
        raise BadBusyAnswer(
            f"stage {ctx.stage.value!r}: busy() must return True, False or None, "
            f"not {answer!r}")
    return answer


@runtime_checkable
class ShowsForApproval(StageHandler, Protocol):
    """The handler of a gated stage that has something to read before a yes."""

    def for_approval(self, ctx: StageContext) -> str:
        """The text to show, such as a spec or a pull request. It only reads,
        and it is asked again every time someone looks. If it raises, there is
        nothing to show, and the panel doesn't take a yes."""
        ...


@runtime_checkable
class AsksIfNeeded(StageHandler, Protocol):
    """The handler of a gated stage that sometimes has nothing to approve."""

    def approval_needed(self, ctx: StageContext) -> bool:
        """False if this run doesn't need the stage. It is then passed over:
        `act` isn't called and nobody is asked. It only reads. Anything other
        than False, an error too, means a person is asked."""
        ...


def read_for_approval(
    runbook: Runbook, run: RunRecord, stage: Stage, audit_reader: AuditReader | None = None,
) -> str | None:
    """What a yes to `stage` is a yes to, or None if its handler doesn't say.
    `audit_reader` is what `ctx.recorded` reads."""
    handler = runbook.handler(stage)
    if not isinstance(handler, ShowsForApproval):
        return None
    text = handler.for_approval(StageContext(
        runbook_id=run.runbook_id, run_id=run.run_id, resource_id=run.resource_id,
        stage=stage, parameters=_stage_parameters(runbook, run.parameters),
        fencing_token=run.fencing_token, _guard=_no_lease,
        _recorded=_recorded_by(audit_reader, run)))
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"stage {stage.value!r} has nothing to show")
    return text


def _no_lease() -> None:
    raise RuntimeError("what is asked before an approval only reads, so it holds no lease")


@runtime_checkable
class PinsSources(Protocol):
    """A handler that runs files of its own (a script), which must be pinned."""

    def pinned_sources(self) -> Sequence[Source]:
        """The files to pin with the runbook. Called once, when the runbook's
        version is worked out."""
        ...


class Runbook:
    """A runbook: its declared stages, each bound to the handler that runs it.

    `version` is an optional label of the author's own ("1.4.0", a commit id).
    `sources` names extra files, folders or modules a handler depends on (a
    script, a template) so they are pinned along with the code. See `version`.
    `parameters` declares what a run needs (see `check_parameters`). Leaving it out
    accepts any parameter; an empty list declares that there are none.
    """

    def __init__(
        self,
        runbook_id: str,
        steps: Sequence[tuple[Stage, StageHandler]],
        *,
        version: str | None = None,
        sources: Sequence[Source] = (),
        parameters: Sequence[Parameter] | None = None,
    ) -> None:
        self._declares_parameters = parameters is not None
        self._parameters = tuple(parameters or ())
        names = [declared.name for declared in self._parameters]
        if len(set(names)) != len(names):
            raise ValueError(f"runbook {runbook_id!r} declares a parameter twice")
        self._definition = RunbookDefinition(
            runbook_id, tuple(stage for stage, _ in steps)
        )
        self._handlers: Mapping[str, StageHandler] = MappingProxyType(
            {stage.value: handler for stage, handler in steps}
        )
        if version is not None and not version.strip():
            raise ValueError("a runbook version label must not be blank")
        self._label = version.strip() if version is not None else None
        self._sources: list[Source] = list(sources)
        # The module that built this runbook is part of what it is.
        built_in = sys._getframe(1).f_globals.get("__name__")
        self._modules: set[str] = {built_in} if isinstance(built_in, str) else set()
        self._modules.update(type(handler).__module__ for _, handler in steps)
        self._version: RunbookVersion | None = None

    @property
    def version(self) -> RunbookVersion:
        """The fingerprint of this runbook's declaration and source code.

        A run is pinned to it when it starts; a later `Runner.run` of the same
        run id refuses to continue if it has changed. Worked out once, on first
        use, from the files as they are then (see `versioning`).
        """
        if self._version is None:
            sources = list(self._sources)
            for handler in self._handlers.values():
                if isinstance(handler, PinsSources):
                    sources.extend(handler.pinned_sources())
            self._version = runbook_version(
                runbook_id=self.runbook_id,
                label=self._label,
                declaration=[
                    (stage.value, stage.reversibility.value, stage.gated,
                     _class_name(self._handlers[stage.value]))
                    for stage in self._definition
                ],
                modules=self._modules,
                sources=sources,
            )
        return self._version

    def add_sources(self, *sources: Source) -> None:
        """Pin more files, folders or modules. Only before `version` is first used."""
        if self._version is not None:
            raise RuntimeError("the runbook's version is already worked out")
        self._sources.extend(sources)

    @property
    def runbook_id(self) -> str:
        return self._definition.runbook_id

    @property
    def definition(self) -> RunbookDefinition:
        """The declared stages (ids, reversibility, gates)."""
        return self._definition

    @property
    def parameters(self) -> tuple[Parameter, ...]:
        """The declared parameters, in order."""
        return self._parameters

    @property
    def declares_parameters(self) -> bool:
        """True if the runbook said what its parameters are (even "none")."""
        return self._declares_parameters

    def handler(self, stage: Stage) -> StageHandler:
        """The handler bound to `stage`."""
        return self._handlers[self._definition.stage(stage.value).value]


# --------------------------------------------------------------------------- #
# Declared parameters
# --------------------------------------------------------------------------- #


class ParameterError(Exception):
    """The parameters given do not fit what the runbook declares; nothing was done."""


def check_parameters(
    runbook: Runbook,
    run_id: str,
    given: Mapping[str, str],
    *,
    runs: RunLog,
    approvals: ApprovalLog,
) -> dict[str, str]:
    """Return the parameters to open run `run_id` with. Only reads the stores.

    A runbook that declares no parameters gets `given` back. Otherwise a new run
    gets `given` plus the defaults of what was left off, and an existing run
    keeps what it saved: a re-run may leave parameters off but not change them.

    Raises:
        ParameterError: Naming every parameter that is missing, unknown or different.
    """
    if not runbook.declares_parameters:
        return dict(given)
    run = runs.get(runbook.runbook_id, run_id)
    names = {declared.name for declared in runbook.parameters}
    problems: list[str] = []
    if run is None:
        saved = {d.name: d.default for d in runbook.parameters if d.default is not None}
        saved.update(given)
        missing = [d.name for d in runbook.parameters if d.required and d.name not in saved]
        unknown = [name for name in given if name not in names]
        if missing:
            problems.append(f"missing required parameter(s): {', '.join(missing)}")
        if unknown:
            problems.append(f"unknown parameter(s): {', '.join(unknown)}")
        problems += [
            f"{d.name} must be {' or '.join(choice.value for choice in d.choices)}, "
            f"not {saved[d.name]!r}" for d in runbook.parameters
            if d.choices and d.name in saved
            and saved[d.name] not in [choice.value for choice in d.choices]]
        if problems:
            raise ParameterError(f"run {run_id} was not started: {'; '.join(problems)}")
        return saved

    saved = dict(run.parameters)
    unknown = [n for n in given if n not in names and n not in saved]
    differs = [n for n, value in given.items()
               if n not in unknown and saved.get(n) != value]
    if unknown:
        problems.append(f"unknown parameter(s): {', '.join(unknown)}")
    if differs:
        problems.append(
            f"parameter(s) {', '.join(differs)} differ from what the run began with; "
            "leave them off, or use a new run id")
    # A change nobody has accepted is left to the version pin (exit 5).
    pinned, current = run.runbook_version, runbook.version.fingerprint
    unaccepted = pinned not in (None, current) and approvals.find_repin(
        run.runbook_id, run.run_id, str(pinned), current) is None
    if run.state is not RunState.SUCCEEDED and not unaccepted:
        missing = [d.name for d in runbook.parameters
                   if d.required and d.default is None and d.name not in saved]
        removed = [n for n in saved if n not in names]
        if missing:
            problems.append(
                f"the runbook now requires parameter(s) {', '.join(missing)}, which "
                "the run has no value for")
        if removed:
            problems.append(
                f"the runbook no longer declares parameter(s) {', '.join(removed)}, "
                "which the run has a value for")
        if missing or removed:
            problems.append("use a new run id or put the old code back")
    if problems:
        raise ParameterError(f"run {run_id} cannot carry on: {'; '.join(problems)}")
    return saved


def _stage_parameters(runbook: Runbook, saved: Mapping[str, str]) -> Mapping[str, str]:
    """The saved parameters, plus defaults for parameters declared since the run began."""
    added = {d.name: d.default for d in runbook.parameters
             if d.default is not None and d.name not in saved}
    return MappingProxyType({**added, **saved}) if added else saved


# --------------------------------------------------------------------------- #
# Progress while a run goes
# --------------------------------------------------------------------------- #


@unique
class StageEventKind(Enum):
    """What just happened to a stage."""

    STARTED = "started"      # the stage is about to run (observe, then act)
    COMPLETED = "completed"  # it ran and finished
    SKIPPED = "skipped"      # an earlier run already finished it
    WAITING = "waiting"      # it needs an approval before it can run
    FAILED = "failed"        # it failed, so the run stops here
    PAUSED = "paused"        # someone asked for a pause, so it did not start
    STOPPED = "stopped"      # the run stopped here with its outcome unknown


@dataclass(frozen=True)
class StageEvent:
    """One step of a run's progress, for a `Runner` progress callback.

    `number` counts from 1, out of `total` stages. `finished` is how many stages
    are done (completed or skipped) so far, this one included. `seconds` is how
    long the stage ran, set on the event that ends a stage started on this run.
    """

    kind: StageEventKind
    stage: Stage
    number: int
    total: int
    finished: int
    seconds: float | None = None
    message: str | None = None


ProgressCallback = Callable[[StageEvent], None]


def format_duration(seconds: float) -> str:
    """4.2s, 3m05s, 1h02m: short enough to read at a glance in a log."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


class _Progress:
    """Tells the callback about one run's stages. Never raises."""

    def __init__(self, callback: ProgressCallback | None, total: int) -> None:
        self._callback = callback
        self._total = total
        self._number = 0
        self._finished = 0
        self._started_at: float | None = None

    def begin(self, number: int) -> None:
        """Move on to stage `number` (counting from 1)."""
        self._number = number
        self._started_at = None

    @property
    def ran(self) -> bool:
        """True if the current stage was started on this run."""
        return self._started_at is not None

    def tell(self, kind: StageEventKind, stage: Stage,
             message: str | None = None) -> None:
        if kind is StageEventKind.STARTED:
            self._started_at = time.monotonic()
        if kind in (StageEventKind.COMPLETED, StageEventKind.SKIPPED):
            self._finished += 1
        seconds = None
        if kind is not StageEventKind.STARTED and self._started_at is not None:
            seconds = time.monotonic() - self._started_at
        if self._callback is None:
            return
        try:
            self._callback(StageEvent(kind, stage, self._number, self._total,
                                      self._finished, seconds, message))
        except Exception:
            _log.exception("progress callback failed on stage %s", stage.value)


# --------------------------------------------------------------------------- #
# What the caller gets back
# --------------------------------------------------------------------------- #


@unique
class RunOutcome(Enum):
    """How a call to `Runner.run` ended. `exit_code` is what a CLI should return."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    WAITING_FOR_APPROVAL = "waiting-for-approval"
    INDETERMINATE = "indeterminate"
    BUSY = "busy"  # another worker holds the lease; nothing was done
    # Someone asked for a pause (`RunLog.ask_pause`), or Azure is still working
    # on a step and this run has waited as long as it may. Nothing is wrong:
    # run the same run id again to carry on.
    PAUSED = "paused"
    LEASE_LOST = "lease-lost"  # this worker lost the lease part way and stopped
    # The runbook's code is not what the run began with; nothing was done.
    RUNBOOK_CHANGED = "runbook-changed"

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self]


_EXIT_CODES: Mapping[RunOutcome, int] = MappingProxyType(
    {
        RunOutcome.SUCCEEDED: 0,
        RunOutcome.FAILED: 1,
        RunOutcome.WAITING_FOR_APPROVAL: 2,
        RunOutcome.INDETERMINATE: 3,
        RunOutcome.LEASE_LOST: 3,
        RunOutcome.BUSY: 4,
        RunOutcome.RUNBOOK_CHANGED: 5,
        RunOutcome.PAUSED: 6,  # the same number Astromech.Automation uses
    }
)


@dataclass(frozen=True)
class RunResult:
    """The outcome of one `Runner.run` call."""

    outcome: RunOutcome
    run: RunRecord | None
    stage: str | None = None  # the stage the run stopped on, if any
    message: str | None = None


# --------------------------------------------------------------------------- #
# Internals
# --------------------------------------------------------------------------- #


class _LeaseLostBeforeAct(PreIssuanceFailure):
    """The lease was lost right before `act`: nothing was issued, so the ledger
    may safely return the record to INTENDED for the next holder."""


class _FinishedOperation:
    """A `LongRunningOperation` for a plain step that already finished."""

    def __init__(self, token: str, failure: str | None = None) -> None:
        self._token = token
        self._failure = failure

    def done(self) -> bool:
        return True

    def status(self) -> str:
        return "Failed" if self._failure is not None else "Succeeded"

    def result(self) -> object:
        if self._failure is not None:
            raise ProviderTerminalFailure(self._failure)
        return None

    def continuation_token(self) -> str:
        return self._token


class _StagePollerFactory:
    def __init__(self, handler: StageHandler, ctx: StageContext) -> None:
        self._handler = handler
        self._ctx = ctx

    def resume(self, continuation_token: str) -> LongRunningOperation:
        if continuation_token.startswith(_SYNC_DONE):
            return _FinishedOperation(continuation_token)
        if continuation_token.startswith(_SYNC_FAILED):
            reason = continuation_token[len(_SYNC_FAILED):]
            return _FinishedOperation(continuation_token, failure=reason)
        if isinstance(self._handler, ResumableStage):
            return self._handler.resume(self._ctx, continuation_token)
        raise TypeError(
            f"stage {self._ctx.stage.value!r} returned a poller but its handler "
            "has no resume(ctx, continuation_token)"
        )


@dataclass(frozen=True)
class _Stop:
    outcome: RunOutcome
    state: RunState | None  # None: do not write the run record (lease lost)
    message: str | None


class _Trail:
    """What the run's audit trail already holds, so a record whose first write
    failed can be written on a later run. Without a reader nothing is known,
    and nothing is caught up."""

    def __init__(self, rows: Sequence[StoredAuditRecord] | None) -> None:
        self._known = rows is not None
        self._seen: set[tuple[str, str, str | None]] = set()
        for row in rows or ():
            p = row.payload
            stage = p.get("stage")
            self.add(str(p.get("action")), str(p.get("ledger_ref")),
                     None if stage is None else str(stage))

    def add(self, action: str, ref: str, stage_id: str | None) -> None:
        self._seen.add((action, ref, stage_id))

    def missing(self, action: str, ref: str, stage_id: str | None) -> bool:
        """True only if the trail is known and holds no such record."""
        return self._known and (action, ref, stage_id) not in self._seen


# --------------------------------------------------------------------------- #
# The Runner
# --------------------------------------------------------------------------- #


class Runner:
    """Runs runbooks. Build one per process and call `run` for each run."""

    def __init__(
        self,
        *,
        lock: FencedLock,
        ledger: OperationLedger,
        runs: RunLog,
        approvals: ApprovalLog,
        audit: AuditEmitter,
        clock: Clock,
        workload_identity: str,
        audit_reader: AuditReader | None = None,
        lease_ttl: timedelta = timedelta(minutes=5),
        renew_every: timedelta | None = None,
        progress: ProgressCallback | None = None,
        operation_wait: timedelta = timedelta(hours=1),
        operation_poll: timedelta = timedelta(seconds=30),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """`audit_reader` lets the Runner catch up audit records whose first
        write failed; pass the same store as the emitter's sink. Without it a
        failed audit write still stops the run, but nothing is caught up.

        `progress` is told about each stage as the run goes (see `StageEvent`).

        `operation_wait` is the longest one run waits for Azure to finish a
        step that was started earlier (or that returned leaving the waiting to
        the Runner); after that the run ends PAUSED. `operation_poll` is the
        time between looks. `sleep` is how the Runner waits (tests pass a fake).
        """
        self._lock = lock
        self._ledger = ledger
        self._runs = runs
        self._approvals = approvals
        self._audit = audit
        self._audit_reader = audit_reader
        self._clock = clock
        self._workload_identity = workload_identity
        self._lease_ttl = lease_ttl
        self._renew_every = renew_every
        self._progress = progress
        self._operation_wait = operation_wait
        self._operation_poll = operation_poll
        self._sleep = sleep

    def run(
        self,
        runbook: Runbook,
        *,
        run_id: str,
        resource_id: str,
        started_by: str,
        parameters: Mapping[str, str] | None = None,
        trip: str | None = None,
        environment: str | None = None,
    ) -> RunResult:
        """Run (or resume) `runbook` against `resource_id` until it finishes,
        fails, reaches a gate without an approval, or cannot safely continue.

        Re-running with the same `run_id` is always safe: finished stages are
        skipped and an in-flight one is resumed, never re-issued.

        A run is pinned to `runbook.version` when it is first opened. If the
        runbook has changed since, the result is RUNBOOK_CHANGED and nothing is
        done, not even a state change, so putting the old code back resumes the
        run. An approver can accept the change instead (`ApprovalLog.record_repin`,
        or ``astromech repin``); the next call then moves the pin and carries on.
        A run that already SUCCEEDED is never checked.

        Args:
            runbook: The runbook to run.
            run_id: Names this piece of work (for example the pipeline run id).
            resource_id: What the run acts on. The lease is held per resource.
            started_by: Who or what asked for the run (recorded and audited).
            parameters: Run parameters, fixed for the life of the run_id. If the
                runbook declares its parameters, a re-run may leave them off.
            trip: For a run started from a runbook set, the trip it is part of.
            environment: The environment that trip began with, if the set has any.

        Gated stages are approved separately (`ApprovalLog.record`, or
        ``astromech approve``), by an identity that is allowed to approve.

        Raises:
            RunMismatchError: If `run_id` exists with another resource or parameters.
            ParameterError: If the parameters do not fit what the runbook declares.
        """
        definition = runbook.definition
        rb = definition.runbook_id
        version = runbook.version
        opening = check_parameters(runbook, run_id, parameters or {},
                                   runs=self._runs, approvals=self._approvals)
        record = self._runs.open(
            runbook_id=rb,
            run_id=run_id,
            resource_id=resource_id,
            parameters=opening,
            started_by=started_by,
            runbook_version=version.fingerprint,
            runbook_label=version.label,
            runbook_sources=version.manifest(),
            trip=trip,
            environment=environment,
        )
        if record.state is RunState.SUCCEEDED:
            return RunResult(RunOutcome.SUCCEEDED, record)

        try:
            lease = self._lock.acquire(resource_id, self._lease_ttl)
        except LockConflictError as exc:
            return RunResult(RunOutcome.BUSY, record, message=str(exc))

        with LeaseKeeper(
            self._lock, lease, self._lease_ttl, self._clock,
            renew_every=self._renew_every,
        ) as keeper:
            return self._run_locked(runbook, record, keeper)

    # ------------------------------------------------------------------ #

    def _run_locked(
        self, runbook: Runbook, record: RunRecord, keeper: LeaseKeeper
    ) -> RunResult:
        definition = runbook.definition
        token = keeper.fencing_token
        checked = self._check_version(runbook.version, record, token)
        if isinstance(checked, RunResult):
            return checked
        record = checked
        try:
            record = self._runs.set_state(
                record.runbook_id, record.run_id, fencing_token=token,
                state=RunState.RUNNING, current_stage=record.current_stage,
                last_error=None,
            )
            if record.pause_asked_by is not None:  # it was for the last time it ran
                record = self._runs.ask_pause(
                    record.runbook_id, record.run_id, None, fencing_token=token)
        except FenceError as exc:
            return RunResult(RunOutcome.LEASE_LOST, record, message=str(exc))
        try:
            trail = self._read_trail(record)
        except Exception as exc:
            return self._park(record, None, token, _audit_failed(
                "the audit trail could not be read, so nothing was done", exc))
        error = self._try_emit(record, None, "run-started", fencing_token=token)
        if error is None:
            error = self._catch_up_approvals(definition, record, trail, token)
        if error is not None:
            return self._park(record, None, token, _audit_failed(
                "the audit trail could not be written, so nothing was done", error))

        stages = list(definition)
        progress = _Progress(self._progress, len(stages))
        for number, stage in enumerate(stages, start=1):
            progress.begin(number)
            stop = self._step(runbook, record, stage, keeper, trail, progress)
            if stop is None:
                if progress.ran:
                    progress.tell(StageEventKind.COMPLETED, stage)
                continue
            if stop.outcome is RunOutcome.WAITING_FOR_APPROVAL:
                progress.tell(StageEventKind.WAITING, stage, stop.message)
            elif stop.state is RunState.PAUSED:
                progress.tell(StageEventKind.PAUSED, stage, stop.message)
            elif stop.outcome is RunOutcome.FAILED:
                progress.tell(StageEventKind.FAILED, stage, stop.message)
            else:
                progress.tell(StageEventKind.STOPPED, stage, stop.message)
            return self._finish(record, stage, stop, token)

        return self._finish(
            record, None, _Stop(RunOutcome.SUCCEEDED, RunState.SUCCEEDED, None), token
        )

    def _check_version(
        self, current: RunbookVersion, record: RunRecord, token: int
    ) -> RunRecord | RunResult:
        """Hold the run to the runbook code it began with.

        Returns the run record to go on with (its pin set or moved if need be),
        or the result to stop with. Refusing changes nothing but the audit trail.
        """
        pinned = record.runbook_version
        if pinned == current.fingerprint:
            return record
        if pinned is not None:
            accepted = self._approvals.find_repin(
                record.runbook_id, record.run_id, pinned, current.fingerprint)
            if accepted is None:
                message = describe_change(
                    runbook_id=record.runbook_id, run_id=record.run_id,
                    pinned_fingerprint=pinned, pinned_label=record.runbook_label,
                    pinned_sources=record.runbook_sources, current=current,
                )
                error = self._try_emit(record, None, "runbook-version-changed",
                                       fencing_token=token, before_state=pinned,
                                       after_state=message)
                _log.warning("run %s: %s", record.key, message)
                return RunResult(RunOutcome.RUNBOOK_CHANGED, record,
                                 stage=record.current_stage,
                                 message=message + _audit_note(error))
            # Audit first, then move the pin: if the audit write fails the pin
            # has not moved, and the next run does both.
            error = self._try_emit(
                record, None, "runbook-repinned", fencing_token=token,
                approval=_repin_as_approval(accepted), before_state=pinned,
                after_state=(f"continues on "
                             f"{describe_version(current.fingerprint, current.label)}"
                             f": {accepted.reason}"),
                ledger_ref=f"{record.key}|{accepted.key}",
            )
            if error is not None:
                return self._park(record, record.current_stage, token, _audit_failed(
                    "the accepted runbook change could not be written to the "
                    "audit trail, so nothing was done", error))
        try:
            return self._runs.pin(
                record.runbook_id, record.run_id, fencing_token=token,
                runbook_version=current.fingerprint, runbook_label=current.label,
                runbook_sources=current.manifest(),
            )
        except FenceError as exc:
            return RunResult(RunOutcome.LEASE_LOST, record, message=str(exc))

    def _read_trail(self, run: RunRecord) -> _Trail:
        if self._audit_reader is None:
            return _Trail(None)
        return _Trail(self._audit_reader.read_run(run.runbook_id, run.run_id))

    def _catch_up_approvals(
        self, definition: RunbookDefinition, run: RunRecord, trail: _Trail, token: int
    ) -> str | None:
        """Write any approval-recorded audit record that `approve` failed to,
        and any runbook-repin-recorded one that `repin` failed to."""
        for repin in self._approvals.repins(run.runbook_id, run.run_id):
            ref = f"{run.key}|{repin.key}"
            if not trail.missing("runbook-repin-recorded", ref, None):
                continue
            error = self._try_emit(run, None, "runbook-repin-recorded",
                                   fencing_token=token,
                                   approval=_repin_as_approval(repin),
                                   before_state=repin.from_version,
                                   after_state=f"{repin.to_version} {_LATE}",
                                   ledger_ref=ref)
            if error is not None:
                return error
            trail.add("runbook-repin-recorded", ref, None)
        for stage_id, approval in sorted(
            self._approvals.get(run.runbook_id, run.run_id).items()
        ):
            if not trail.missing("approval-recorded", run.key, stage_id):
                continue
            try:
                stage = definition.stage(stage_id)
            except UnknownStageError:
                continue  # an approval for a stage this runbook no longer has
            error = self._try_emit(run, stage, "approval-recorded",
                                   fencing_token=token, approval=approval,
                                   after_state=_LATE)
            if error is not None:
                return error
            trail.add("approval-recorded", run.key, stage_id)
        return None

    def _park(
        self, record: RunRecord, stage_id: str | None, token: int, message: str
    ) -> RunResult:
        """Stop as INDETERMINATE without writing to the audit trail (it is the
        audit trail that failed), recording why on the run record."""
        _log.warning("run %s: indeterminate: %s", record.key, message)
        try:
            record = self._runs.set_state(
                record.runbook_id, record.run_id, fencing_token=token,
                state=RunState.INDETERMINATE, current_stage=stage_id,
                last_error=message,
            )
        except FenceError as exc:
            return RunResult(RunOutcome.LEASE_LOST, record, stage=stage_id,
                             message=str(exc))
        except Exception:  # the state store failed too; still report why
            _log.exception("run %s: could not record the state", record.key)
        return RunResult(RunOutcome.INDETERMINATE, record, stage=stage_id,
                         message=message)

    def _finish(
        self, record: RunRecord, stage: Stage | None, stop: _Stop, token: int
    ) -> RunResult:
        stage_id = stage.value if stage is not None else None
        if stop.state is not None:
            is_error = stop.state in (RunState.FAILED, RunState.INDETERMINATE)
            try:
                record = self._runs.set_state(
                    record.runbook_id, record.run_id, fencing_token=token,
                    state=stop.state, current_stage=stage_id,
                    last_error=stop.message if is_error else None,
                )
            except FenceError as exc:
                stop = _Stop(RunOutcome.LEASE_LOST, None, str(exc))
        error = self._try_emit(
            record, stage, f"run-{stop.outcome.value}", fencing_token=token,
            after_state=stop.message,
        )
        if error is not None and stop.state is not None:
            return self._park(record, stage_id, token, _audit_failed(
                f"the run ended {stop.outcome.value} but its audit record could "
                "not be written", error))
        quiet = (RunOutcome.SUCCEEDED, RunOutcome.WAITING_FOR_APPROVAL)
        log = (_log.info if stop.outcome in quiet or stop.state is RunState.PAUSED
               else _log.warning)
        where = f" at {stage_id}" if stage_id else ""
        why = f": {stop.message}" if stop.message else ""
        log("run %s: %s%s%s", record.key, stop.outcome.value, where, why)
        return RunResult(stop.outcome, record, stage=stage_id, message=stop.message)

    def _step(
        self, runbook: Runbook, run: RunRecord, stage: Stage, keeper: LeaseKeeper,
        trail: _Trail, progress: _Progress,
    ) -> _Stop | None:
        """Run one stage. Return None to go on to the next stage, or a `_Stop`."""
        token = keeper.fencing_token
        rb, run_id, resource_id = run.runbook_id, run.run_id, run.resource_id
        existing = self._ledger.lookup(rb, run_id, stage, resource_id)
        approval = (
            self._approvals.find(rb, run_id, stage.value) if stage.gated else None
        )

        if existing is not None and existing.stage != stage:
            message = (
                f"stage {stage.value!r} policy changed since it was recorded "
                f"(stored {_policy(existing.stage)}, declared {_policy(stage)}); "
                "use a new run_id or restore the old declaration"
            )
            error = self._try_emit(run, stage, "stage-policy-drift",
                                   fencing_token=token, record=existing,
                                   after_state=message)
            return _Stop(RunOutcome.FAILED, RunState.FAILED,
                         message + _audit_note(error))
        if existing is not None and existing.state is OperationState.COMPLETED:
            error = self._catch_up(run, stage, "stage-completed", existing,
                                   approval, trail, token)
            if error is not None:
                return self._audit_stop(stage, error)
            progress.tell(StageEventKind.SKIPPED, stage)
            return None
        if existing is not None and existing.state is OperationState.FAILED:
            error = self._catch_up(run, stage, "stage-failed", existing,
                                   approval, trail, token)
            return _Stop(RunOutcome.FAILED, RunState.FAILED,
                         (existing.post_condition or "stage failed")
                         + _audit_note(error))

        unneeded = (stage.gated and approval is None
                    and _nothing_to_approve(runbook, run, stage))
        if stage.gated and approval is None and not unneeded:
            error = self._try_emit(run, stage, "stage-waiting-for-approval",
                                   fencing_token=token)
            return _Stop(RunOutcome.WAITING_FOR_APPROVAL,
                         RunState.WAITING_FOR_APPROVAL,
                         _audit_note(error).strip("; ") or None)

        latest = self._runs.get(rb, run_id)
        if latest is not None and latest.pause_asked_by is not None:
            return _Stop(RunOutcome.PAUSED, RunState.PAUSED, describe_pause(latest))

        reported: list[StageOutput] = []
        progress.tell(StageEventKind.STARTED, stage)
        try:
            self._runs.set_state(
                rb, run_id, fencing_token=token, state=RunState.RUNNING,
                current_stage=stage.value, last_error=None,
            )
            result = self._execute(runbook, run, stage, existing, keeper, trail,
                                   reported, unneeded=unneeded)
        except (_LeaseLostBeforeAct, LeaseLostError, FenceError) as exc:
            return self._lease_lost(run, stage, token, exc)
        except StillRunning as exc:
            # Not an error. Azure is still working and this run has waited as
            # long as it may. The run stays RUNNING, the stage stays
            # IN_PROGRESS with its handle, and the next run of the same run id
            # picks the wait up again.
            message = str(exc)
            error = self._try_emit(run, stage, "stage-still-running",
                                   fencing_token=token, approval=approval,
                                   after_state=message, output=_last(reported))
            return _Stop(RunOutcome.PAUSED, RunState.RUNNING,
                         message + _audit_note(error))
        except Exception as exc:
            current = self._ledger.lookup(rb, run_id, stage, resource_id)
            # The same error can come from a look at the world: a check whose
            # interpreter has gone raises it too. While the record is IN_PROGRESS
            # `act` has run, so it does not mean that nothing was started.
            acted = current is not None and current.state is OperationState.IN_PROGRESS
            if not isinstance(exc, PreIssuanceFailure) or acted:
                return self._outcome_unknown(run, stage, token, exc, current,
                                             approval, _last(reported))
            message = f"rejected before anything started (safe to re-run): {exc}"
            error = self._try_emit(run, stage, "stage-pre-issuance-failure",
                                   fencing_token=token, approval=approval,
                                   after_state=message)
            return _Stop(RunOutcome.FAILED, RunState.FAILED,
                         message + _audit_note(error))

        if result.state is OperationState.COMPLETED:
            error = self._try_emit(run, stage, "stage-completed",
                                   fencing_token=token, record=result,
                                   approval=approval, output=_last(reported))
            if error is not None:
                return self._audit_stop(stage, error)
            trail.add("stage-completed", result.key, stage.value)
            return None
        if result.state is OperationState.FAILED:
            error = self._try_emit(run, stage, "stage-failed", fencing_token=token,
                                   record=result, approval=approval,
                                   output=_last(reported))
            if error is None:
                trail.add("stage-failed", result.key, stage.value)
            return _Stop(RunOutcome.FAILED, RunState.FAILED,
                         (result.post_condition or "stage failed")
                         + _audit_note(error))
        message = _unknown_outcome(stage, result, None)
        error = self._try_emit(run, stage, "stage-indeterminate",
                               fencing_token=token, record=result,
                               approval=approval, after_state=message,
                               output=_last(reported))
        return _Stop(RunOutcome.INDETERMINATE, RunState.INDETERMINATE,
                     message + _audit_note(error))

    def _catch_up(
        self, run: RunRecord, stage: Stage, action: str, record: LedgerRecord,
        approval: Approval | None, trail: _Trail, token: int,
    ) -> str | None:
        """Write the stage's terminal audit record if an earlier run failed to.
        Return None when the trail is complete, or why the write failed."""
        if not trail.missing(action, record.key, stage.value):
            return None
        after = f"{record.post_condition} {_LATE}" if record.post_condition else _LATE
        error = self._try_emit(run, stage, action, fencing_token=token,
                               record=record, approval=approval, after_state=after)
        if error is None:
            trail.add(action, record.key, stage.value)
        return error

    @staticmethod
    def _audit_stop(stage: Stage, error: str) -> _Stop:
        return _Stop(RunOutcome.INDETERMINATE, RunState.INDETERMINATE, _audit_failed(
            f"stage {stage.value} finished but its audit record could not be "
            "written", error))

    def _execute(
        self,
        runbook: Runbook,
        run: RunRecord,
        stage: Stage,
        existing: LedgerRecord | None,
        keeper: LeaseKeeper,
        trail: _Trail,
        reported: list[StageOutput],
        *,
        unneeded: bool,
    ) -> LedgerRecord:
        handler = runbook.handler(stage)
        token = keeper.fencing_token

        def save(url: str) -> None:
            # Behind ctx.save_operation. Check the lease first: a worker that
            # lost it must not write. Then store the URL on this stage's
            # ledger record, which is IN_PROGRESS by the time `act` runs. A
            # failed read of the lease must not throw away the only handle to
            # work Azure has already accepted. The
            # ledger write is fenced by the token and re-reads the stored row,
            # so `record` (set further down, before `act` can run) only has to
            # name the right row.
            keeper.ensure_not_lost()
            assert record is not None
            self._ledger.record_lro_token(
                record, fencing_token=token, lro_token=f"{ARM_OPERATION}{url}")

        def saved() -> str | None:
            # Behind ctx.saved_operation: the URL on this stage's ledger
            # record right now, if it is one save_operation wrote.
            stored = self._ledger.lookup(run.runbook_id, run.run_id, stage,
                                         run.resource_id)
            return saved_operation_url(stored.lro_token) if stored is not None else None

        ctx = StageContext(
            runbook_id=run.runbook_id, run_id=run.run_id,
            resource_id=run.resource_id, stage=stage,
            parameters=_stage_parameters(runbook, run.parameters),
            fencing_token=token, _guard=keeper.ensure_held,
            _in_date=keeper.ensure_in_date,
            _record=reported.append, _save=save, _saved=saved,
            _recorded=_recorded_by(self._audit_reader, run),
        )

        def observe() -> str:
            keeper.ensure_not_lost()  # it only looks
            return handler.observe(ctx)

        def begin() -> LongRunningOperation:
            # The "still mine?" check right before the side effect. Raised as a
            # pre-issuance failure so the ledger puts the record back to INTENDED
            # (nothing was issued) instead of leaving it torn. A lease that
            # could not be checked is no reason to act, and nothing was issued
            # then either.
            try:
                keeper.ensure_held()
            except LeaseLostError as exc:
                raise _LeaseLostBeforeAct(str(exc)) from exc
            except LeaseCheckError as exc:
                raise PreIssuanceFailure(str(exc)) from exc
            if unneeded:  # nobody approved it, so `act` must not be called
                reported.append(StageOutput(nothing_to_do=True))
                return _FinishedOperation(f"{_SYNC_DONE}{stage.value}")
            try:
                operation = handler.act(ctx)
            except ProviderTerminalFailure as exc:
                return _FinishedOperation(f"{_SYNC_FAILED}{exc}", str(exc))
            if operation is None:
                # Did `act` save an operation URL? Then hand that same token
                # back, so the ledger keeps the URL and run_operation settles
                # the stage by asking Azure (waiting if it must), instead of
                # the URL being overwritten by a plain "finished" marker.
                stored = self._ledger.lookup(run.runbook_id, run.run_id, stage,
                                             run.resource_id)
                saved = stored.lro_token if stored is not None else None
                if saved_operation_url(saved) is not None:
                    assert saved is not None
                    return _FinishedOperation(saved)
                return _FinishedOperation(f"{_SYNC_DONE}{stage.value}")
            return operation

        # How run_operation waits for a step that Azure is still working on.
        # These only look and wait, so one failed read of the lease does not end
        # a wait for work that is already under way.
        waiting_since = self._clock.now()

        def poll(url: str) -> OperationStatus:
            keeper.ensure_not_lost()
            assert isinstance(handler, PollsOperation)
            try:
                status: object = handler.operation_status(ctx, url)
            except LeaseLostError:
                raise
            except Exception as exc:  # could not ask, whatever the reason
                return OperationStatus(Progress.UNKNOWN, f"{type(exc).__name__}: {exc}")
            if not isinstance(status, OperationStatus):
                raise TypeError(f"stage {stage.value}: operation_status must return "
                                f"an OperationStatus, not {status!r}")
            return status

        def busy() -> bool | None:
            keeper.ensure_not_lost()
            return stage_busy(handler, ctx)

        def pause() -> bool:
            # Still our lease? (The keeper renews it in the background.)
            keeper.ensure_not_lost()
            # Stop waiting once another interval would pass the limit.
            waited = self._clock.now() - waiting_since
            if waited + self._operation_poll > self._operation_wait:
                return False
            self._sleep(self._operation_poll.total_seconds())
            return True

        watch = OperationWatch(
            poll=poll if isinstance(handler, PollsOperation) else None,
            busy=busy, pause=pause,
            # A handler whose act only starts the work it saves a URL for
            # (AutomationRunbookStage) says so with this attribute.
            act_only_starts=bool(getattr(handler, "act_only_starts", False)),
        )

        keeper.ensure_not_lost()
        desired = None if unneeded else handler.desired(ctx)
        record = existing
        if record is None:
            record = self._ledger.record_intent(
                runbook_id=run.runbook_id, run_id=run.run_id, stage=stage,
                resource_id=run.resource_id, intent=f"run stage {stage.value}",
                fencing_token=token, observed_pre_state=observe(),
                expected_post_condition=desired,
            )
            # Raises on failure: that stops the stage before anything acts.
            self._emit(run, stage, "stage-intent-recorded", fencing_token=token,
                       record=record)
            trail.add("stage-intent-recorded", record.key, stage.value)
        elif trail.missing("stage-intent-recorded", record.key, stage.value):
            self._emit(run, stage, "stage-intent-recorded", fencing_token=token,
                       record=record, after_state=_LATE)
            trail.add("stage-intent-recorded", record.key, stage.value)
        return run_operation(
            self._ledger, record,
            fencing_token=token,
            desired_state=desired,
            observe=observe,
            begin=begin,
            poller_factory=_StagePollerFactory(handler, ctx),
            watch=watch,
        )

    def _outcome_unknown(
        self, run: RunRecord, stage: Stage, token: int, exc: Exception,
        record: LedgerRecord | None, approval: Approval | None,
        output: StageOutput | None,
    ) -> _Stop:
        _log.error("run %s stage %s", run.key, stage.value, exc_info=exc)
        message = _unknown_outcome(stage, record, f"{type(exc).__name__}: {exc}")
        error = self._try_emit(run, stage, "stage-error", fencing_token=token,
                               record=record, approval=approval,
                               after_state=message, output=output)
        return _Stop(RunOutcome.INDETERMINATE, RunState.INDETERMINATE,
                     message + _audit_note(error))

    def _lease_lost(
        self, run: RunRecord, stage: Stage, token: int, exc: Exception
    ) -> _Stop:
        message = f"lease lost, stopped before acting further: {exc}"
        error = self._try_emit(run, stage, "lease-lost", fencing_token=token,
                               after_state=message)
        return _Stop(RunOutcome.LEASE_LOST, None, message + _audit_note(error))

    def _try_emit(
        self,
        run: RunRecord,
        stage: Stage | None,
        action: str,
        *,
        fencing_token: int,
        record: LedgerRecord | None = None,
        approval: Approval | None = None,
        before_state: str | None = None,
        after_state: str | None = None,
        ledger_ref: str | None = None,
        output: StageOutput | None = None,
    ) -> str | None:
        """`_emit`, but return why it failed (None on success) instead of raising."""
        try:
            self._emit(run, stage, action, fencing_token=fencing_token,
                       record=record, approval=approval, before_state=before_state,
                       after_state=after_state, ledger_ref=ledger_ref,
                       output=output)
        except Exception as exc:
            _log.exception("run %s: audit write %r failed", run.key, action)
            return f"{type(exc).__name__}: {exc}"
        return None

    def _emit(
        self,
        run: RunRecord,
        stage: Stage | None,
        action: str,
        *,
        fencing_token: int,
        record: LedgerRecord | None = None,
        approval: Approval | None = None,
        before_state: str | None = None,
        after_state: str | None = None,
        ledger_ref: str | None = None,
        output: StageOutput | None = None,
    ) -> None:
        if after_state is None and record is not None:
            after_state = record.post_condition
        digests: tuple[str, ...] = (
            (record.artifact_digest,) if record and record.artifact_digest else ())
        exit_codes: tuple[int, ...] = ()
        if output is not None:
            digests += output.digests
            exit_codes = output.exit_codes
            if output.text:
                after_state = (f"{after_state}\n{output.text}" if after_state
                               else output.text)
            if output.nothing_to_do:
                after_state = f"{after_state or ''}\n{NOTHING_TO_DO}".strip()
            elif output.sent_back:
                after_state = f"{after_state or ''}\n{SENT_BACK}".strip()
        claims = json.dumps(
            {"resource_id": run.resource_id, "parameters": dict(run.parameters),
             "runbook_version": run.runbook_version,
             "astromech_version": __version__},
            sort_keys=True,
        )
        self._audit.emit(
            runbook_id=run.runbook_id,
            run_id=run.run_id,
            stage=stage,
            action=action,
            request_claims=claims,
            human_identity=approval.approved_by if approval else run.started_by,
            workload_identity=self._workload_identity,
            approval_ref=approval.reference if approval else "",
            fencing_token=fencing_token,
            before_state=(
                before_state if before_state is not None
                else (record.observed_pre_state if record else None)
            ),
            after_state=after_state,
            rpo_snapshot=None,
            artifact_digests=digests,
            native_exit_codes=exit_codes,
            ledger_ref=ledger_ref or (record.key if record else run.key),
        )


def _nothing_to_approve(runbook: Runbook, run: RunRecord, stage: Stage) -> bool:
    """Whether a gated stage's handler says that this run doesn't need it."""
    handler = runbook.handler(stage)
    if not isinstance(handler, AsksIfNeeded):
        return False
    try:
        return handler.approval_needed(StageContext(
            runbook_id=run.runbook_id, run_id=run.run_id, resource_id=run.resource_id,
            stage=stage, parameters=_stage_parameters(runbook, run.parameters),
            fencing_token=run.fencing_token, _guard=_no_lease)) is False
    except Exception:  # it can't tell, so a person is asked
        _log.exception("run %s stage %s: approval_needed failed", run.key, stage.value)
        return False


def _last(reported: Sequence[StageOutput]) -> StageOutput | None:
    return reported[-1] if reported else None


def _class_name(handler: StageHandler) -> str:
    kind = type(handler)
    return f"{kind.__module__}.{kind.__qualname__}"


def _repin_as_approval(repin: Repin) -> Approval:
    """A repin in the shape `_emit` takes: who accepted it, and why."""
    return Approval("", approved_by=repin.approved_by, reference=repin.reason)


def _unknown_outcome(
    stage: Stage, record: LedgerRecord | None, error: str | None
) -> str:
    """Explain a stage whose outcome is not known, and what to do about it."""
    reason = error or (record.last_error if record is not None else None)
    cause = f" ({reason})" if reason else ""
    if (
        record is not None
        and record.state is OperationState.IN_PROGRESS
        and record.lro_token is None
        and stage.irreversible
    ):
        return (
            f"irreversible step was started but its outcome is unknown{cause} and "
            "there is no handle to re-attach to; an operator must check the "
            "resource, then reopen the ledger record"
        )
    saved = saved_operation_url(record.lro_token) if record is not None else None
    if (
        record is not None
        and record.state is OperationState.IN_PROGRESS
        and saved is not None
        and is_automation_job_url(saved)
        and stage.irreversible
    ):
        # An irreversible child runbook stage whose job could not be read (or
        # is waiting for a person). The job is never started a second time.
        return (
            f"irreversible child job could not be settled{cause}. It will not be "
            "started again. Look at the job in the Automation account; once it "
            "has finished, re-run the same run_id. If Azure has no such job, an "
            "operator must check the resource, then reopen the ledger record"
        )
    if (
        record is not None
        and record.state is OperationState.IN_PROGRESS
        and saved is not None
        and stage.irreversible
    ):
        # The saved URL proves Azure accepted the request, but nothing could
        # say how it went (no way to ask the URL, and no busy check, or no
        # clear answer from either). Re-running does no harm: the stage
        # completes by itself once its check shows the desired state, and it
        # is never started a second time.
        return (
            f"irreversible step was accepted by Azure but its result could not "
            f"be read{cause}. It will not be started again. Re-run the same "
            "run_id once Azure has finished: the stage completes if its check "
            "shows the desired state. Otherwise an operator must check the resource"
        )
    state = record.state.value if record is not None else "not started"
    return (
        f"stage left {state}; its outcome is not known yet{cause}. "
        "Re-run the same run_id to resume it"
    )


def _audit_failed(what: str, error: object) -> str:
    return (f"{what} ({error}). Fix the audit store, then re-run the same run_id: "
            "nothing is done twice, and the missing record is written then")


def _audit_note(error: str | None) -> str:
    return "" if error is None else f"; its audit record could not be written ({error})"


def _policy(stage: Stage) -> str:
    return f"{stage.reversibility.value}, gated={stage.gated}"


__all__ = [
    "ParameterError",
    "PinsSources",
    "ProgressCallback",
    "ResumableStage",
    "RunOutcome",
    "RunResult",
    "Runbook",
    "Runner",
    "StageContext",
    "StageEvent",
    "StageEventKind",
    "StageHandler",
    "StageOutput",
    "check_parameters",
    "format_duration",
]
