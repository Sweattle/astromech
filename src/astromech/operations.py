"""Execution layer for operations — the irreversible-op contract.

Sits above the reversibility-agnostic `OperationLedger`. `run_operation` reconciles toward a declared desired state, invokes an irreversible
operation at most once, and persists the Azure long-running-operation (LRO)
continuation token to the ledger so a crashed worker RE-ATTACHES to the in-flight
operation instead of re-issuing it.

The LRO is a narrow `Protocol` seam: the real adapter wraps an ``azure-mgmt``
``LROPoller`` (supplied by the caller); tests inject in-memory fakes. No live Azure here.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from dataclasses import dataclass
from enum import Enum, unique
from typing import Callable, Protocol

from .leasekeeper import LeaseLostError
from .ledger import LedgerRecord, OperationLedger, PostConditionError, ReplayError
from .models import OperationState

_log = logging.getLogger(__name__)

# Backstop cap for reload-and-redispatch on lost CAS races. A single
# reload recovers the common case; the cap prevents unbounded spinning under
# pathological contention. Exhausting it leaves the record IN_PROGRESS (surfaced
# INDETERMINATE upstream) — never a blind duplicate begin().
_MAX_REDISPATCH = 3

# The handle of a request Azure has accepted but not finished: the Azure
# Resource Manager "async operation" URL (the Azure-AsyncOperation or Location
# header of a 202 answer). A stage saves it with `ctx.save_operation(url)` the
# moment Azure accepts, so a run that dies during the wait leaves proof that
# the request landed, and somewhere to ask how it went. It is kept in the
# ledger's `lro_token` column with this prefix, which tells it apart from an
# SDK poller's own token. Astromech.Automation (PowerShell) uses the same
# prefix, so each tool can read a row the other wrote.
ARM_OPERATION = "astromech:arm-op:"


def saved_operation_url(token: str | None) -> str | None:
    """The URL saved by `save_operation`, if `token` (a ledger record's
    `lro_token`) holds one; otherwise None."""
    if token is not None and token.startswith(ARM_OPERATION):
        return token[len(ARM_OPERATION):]
    return None


@unique
class Progress(Enum):
    """How an operation Azure accepted is getting on."""

    RUNNING = "running"      # Azure is still working on it
    SUCCEEDED = "succeeded"  # Azure says it finished
    FAILED = "failed"        # Azure says it failed or was cancelled
    STUCK = "stuck"          # will not finish by itself: a person must act
                             # (an Automation job that is Suspended, say)
    GONE = "gone"            # Azure has no record of it (any more)
    UNKNOWN = "unknown"      # could not find out (no answer, or no way to ask)


@dataclass(frozen=True)
class OperationStatus:
    """The answer to "how is that operation getting on?", with Azure's own
    words in `detail` when there are any."""

    progress: Progress
    detail: str | None = None


def arm_operation_status(status_code: int, body: str | None) -> OperationStatus:
    """Read Azure's answer to a GET of a saved operation URL.

    This only reads the answer; sending the GET (and signing in) is the
    caller's job. Azure answers in one of two styles, and both are handled:

    * Azure-AsyncOperation URL: HTTP 200 with a JSON body whose ``status`` is
      ``Succeeded``, ``Failed``, ``Canceled`` or something else ("InProgress",
      "Updating", "Dequeued"...) while it is still working.
    * Location URL: HTTP 202 while it is still working, then 200 or 204.

    404 and 410 are GONE: Azure keeps an operation's record only for a while.
    Anything else that is not a clear answer comes back as UNKNOWN, never as a
    guess: "failed" would condemn a change that may yet finish, and
    "succeeded" would skip the wait.
    """
    if status_code == 202:
        return OperationStatus(Progress.RUNNING)
    if status_code == 204:
        return OperationStatus(Progress.SUCCEEDED)
    if status_code == 200:
        status: object = None
        error: object = None
        try:
            parsed = json.loads(body) if body and body.strip() else None
        except ValueError:
            return OperationStatus(Progress.UNKNOWN, "the answer was not JSON")
        if isinstance(parsed, dict):
            # Azure is not consistent about the case of property names.
            lowered = {str(k).lower(): v for k, v in parsed.items()}
            status, error = lowered.get("status"), lowered.get("error")
        if not isinstance(status, str) or not status.strip():
            # A Location URL answers 200 with the finished resource (or with
            # nothing) and no status: that means done.
            return OperationStatus(Progress.SUCCEEDED)
        word = status.strip().lower()
        if word == "succeeded":
            return OperationStatus(Progress.SUCCEEDED)
        if word in ("failed", "canceled", "cancelled"):
            return OperationStatus(Progress.FAILED, _arm_error(status, error))
        # Any other status is a way of saying "not finished yet".
        return OperationStatus(Progress.RUNNING, status.strip())
    if status_code in (404, 410):
        # Azure only keeps an operation's record for a while.
        return OperationStatus(
            Progress.GONE, f"Azure no longer has the operation (HTTP {status_code})")
    return OperationStatus(Progress.UNKNOWN, f"HTTP {status_code}")


# An Automation job, as Resource Manager names it. `AutomationRunbookStage`
# saves the URL of the child job it starts, and a job answers in its own way
# (see `automation_job_status`), so it is told apart by its shape.
# Astromech.Automation's $script:AstroJobPath is the twin.
JOB_PATH = re.compile(
    r"^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Automation/"
    r"automationAccounts/[^/]+/jobs/[^/]+$", re.IGNORECASE)


def is_automation_job_url(url: str) -> bool:
    """True when a saved URL is an Automation job rather than an async operation."""
    try:
        return JOB_PATH.match(urllib.parse.urlsplit(url).path) is not None
    except ValueError:
        return False


# Job statuses that will not change without a person, as the Automation Job
# REST API lists them.
_JOB_STUCK = ("suspended", "blocked", "disconnected")


def automation_job_status(status_code: int, body: str | None) -> OperationStatus:
    """Read Azure's answer to a GET of an Automation job.

    * ``Completed`` is SUCCEEDED.
    * ``Failed`` and ``Stopped`` are FAILED (Failed carries the job's exception).
    * ``Suspended``, ``Blocked`` and ``Disconnected`` are STUCK: the job will
      not finish by itself, a person must resume or stop it.
    * Any other status (New, Activating, Running, Resuming, Suspending,
      Stopping, Removing) is RUNNING.

    As for any operation, an answer that is not clear is UNKNOWN, never a
    guess. 404 is GONE: Azure has no job by that name: it was never created, or
    it is older than Automation keeps jobs. (Astromech.Automation's
    Get-AstroJobState is the twin.)
    """
    if status_code in (404, 410):
        return OperationStatus(
            Progress.GONE,
            f"Azure has no such Automation job (HTTP {status_code}): it was never "
            "created, or it is older than Automation keeps jobs")
    if status_code != 200:
        return OperationStatus(Progress.UNKNOWN, f"HTTP {status_code}")
    try:
        parsed = json.loads(body) if body and body.strip() else None
    except ValueError:
        return OperationStatus(Progress.UNKNOWN, "the answer was not JSON")
    status: object = None
    exception: object = None
    if isinstance(parsed, dict):
        lowered = {str(k).lower(): v for k, v in parsed.items()}
        props = lowered.get("properties")
        if isinstance(props, dict):
            inner = {str(k).lower(): v for k, v in props.items()}
            status, exception = inner.get("status"), inner.get("exception")
    if not isinstance(status, str) or not status.strip():
        return OperationStatus(Progress.UNKNOWN, "the job has no status")
    word = status.strip()
    lower = word.lower()
    if lower == "completed":
        return OperationStatus(Progress.SUCCEEDED)
    # "Failed, waiting for resources" (the fair share limit, three times) is
    # a failure too, so "Failed" and any "Failed, ..." status are one.
    if lower == "failed" or lower.startswith("failed,"):
        why = f"child job Failed: {exception}" if exception else "child job Failed"
        # Keep the reason short: it goes into the ledger and the summary line.
        if len(why) > 500:
            why = why[:500] + " ...[cut]"
        return OperationStatus(Progress.FAILED, why)
    if lower == "stopped":
        return OperationStatus(Progress.FAILED, "child job was Stopped")
    if lower in _JOB_STUCK:
        return OperationStatus(
            Progress.STUCK,
            f"child job is {word}; it will not finish by itself. Resume or stop it "
            "in the Automation account, then run the same run_id again")
    return OperationStatus(Progress.RUNNING, f"child job is {word}")


def _arm_error(status: str, error: object) -> str:
    """Azure's reason for a failed operation, as short text."""
    if isinstance(error, dict):
        lowered = {str(k).lower(): v for k, v in error.items()}
        parts = [str(lowered[k]) for k in ("code", "message") if lowered.get(k)]
        if parts:
            return f"{status.strip()}: {': '.join(parts)}"
    return status.strip()


@dataclass(frozen=True)
class OperationWatch:
    """What `run_operation` uses to wait for an operation that was started
    earlier, instead of giving up on it.

    `poll` asks Azure about a saved operation URL (None if nothing can).
    `busy` says whether the resource is mid-change: True, False, or None for
    "cannot tell". `pause` waits one polling interval and returns False once
    the time allowed for waiting is used up.

    `act_only_starts` is True for a stage whose `act` only STARTS the work
    and saves its URL (`AutomationRunbookStage`): `act` returning then says
    nothing about how the work went, so the saved URL's own answer is waited
    for before the check is asked, and no answer is not taken as success.
    """

    poll: Callable[[str], OperationStatus] | None
    busy: Callable[[], bool | None]
    pause: Callable[[], bool]
    act_only_starts: bool = False


class BadBusyAnswer(TypeError):
    """A handler's `busy` returned something other than True, False or None. That is
    a mistake in the runbook, not Azure being out of reach."""


class StillRunning(Exception):
    """Azure is still working on the operation and the time allowed for waiting
    ran out. Nothing is wrong: the record stays IN_PROGRESS with its handle,
    and running the same run id again carries on waiting."""


class LongRunningOperation(Protocol):
    """The part of an ``azure-mgmt`` ``LROPoller`` this layer needs."""

    def done(self) -> bool:
        """True once the operation has reached a terminal state."""
        ...

    def status(self) -> str:
        """Provider status string (e.g. 'Succeeded', 'Failed')."""
        ...

    def result(self) -> object:
        """Block until terminal; raise on failure. Returns the operation result."""
        ...

    def continuation_token(self) -> str:
        """An opaque, persistable handle to re-attach to this operation."""
        ...


class PollerFactory(Protocol):
    """Rehydrates a poller from a persisted continuation token."""

    def resume(self, continuation_token: str) -> LongRunningOperation:
        """Re-attach to an in-flight operation (SDK ``from_continuation_token``)."""
        ...


class PollerTimeout(Exception):
    """A LOCAL timeout while awaiting the LRO (the operation may still be running).
    Not a provider failure: keep the record IN_PROGRESS + persisted token so a resume
    re-attaches. The concrete adapter raises this from `result()` on its own deadline."""


class ProviderTerminalFailure(Exception):
    """A provider-CONFIRMED terminal rejection of the operation. The only post-issuance
    signal that maps to FAILED. The concrete adapter raises this after classifying a
    real Azure terminal-failure response."""


class PreIssuanceFailure(Exception):
    """The provider rejected the request BEFORE the operation was issued — a throttling
    429, an auth rejection, a validation error. Provably nothing was started, so a
    re-attempt cannot duplicate an irreversible mutation: this is the ONE failure class
    that is safe to retry automatically, and the only thing `AccountOutcome.retryable`
    was ever meant to mean.

    The concrete adapter raises this after classifying the response. An UNCLASSIFIED
    exception must NEVER be widened into this: an ambiguous failure (a socket timeout
    that may have been accepted server-side) has to keep the record torn and resumable
    for an operator, because re-issuing it could apply the mutation twice.
    """


def run_operation(
    ledger: OperationLedger,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    poller_factory: PollerFactory,
    watch: OperationWatch | None = None,
) -> LedgerRecord:
    """Execute one operation under the irreversible-op contract.

    `watch` is how an operation that was started earlier is waited for: a
    saved operation URL is polled, or failing that the resource's busy check
    is asked, and while Azure is still working this waits (raising
    `StillRunning` when the time allowed runs out). Without it, a stage that
    was started and left no poller token is reported as before.

    - Reconcile-toward-desired: if already at `desired_state`, complete without
      invoking `begin` (declarative, never blind-toggle).
    - One-shot: a fresh operation invokes `begin` once, persists the LRO token,
      awaits it, verifies the post-condition, and completes/fails.
    - Never re-issue: an IN_PROGRESS op is finalised by re-attaching to its
      persisted token — `begin` is never called twice for an irreversible stage.

    `desired_state=None` declares the operation UNVERIFIABLE: the provider exposes no
    observable that distinguishes "done" from "not done" (for example, a
    "force" action whose guard only runs when the target is already in the end state,
    so a successful run moves nothing a reader can see). Such an
    operation still gets the full ledger: recorded intent, a persisted LRO token, and
    at-most-once issuance under a fence. What it does NOT get is reconcile-toward-desired
    or post-condition verification — there is nothing to reconcile against, so the LRO's
    own verdict is the only evidence, and `observe()` is recorded for the audit trail
    without being asserted on. Callers must pair this with an intent whose
    `expected_post_condition` is None, or the pre-invoke guard fails the op closed.

    Idempotent under replay: a COMPLETED/FAILED record is returned unchanged.

    Contention-safe: the state dispatch runs inside a bounded reload loop. Losing a
    CAS race (a concurrent worker advanced the record) surfaces as `ReplayError`; we
    reload the now-current record and redispatch by its new state. A lost `begin`
    race lands the reload in the IN_PROGRESS branch (resume, no new `begin`). If the
    cap is exhausted we return the latest snapshot (IN_PROGRESS -> INDETERMINATE
    upstream) rather than re-issuing an irreversible operation.
    """
    for _attempt in range(_MAX_REDISPATCH):
        stored = ledger.get(record) or record
        try:
            return _dispatch(
                ledger, stored, record,
                fencing_token=fencing_token,
                desired_state=desired_state,
                observe=observe,
                begin=begin,
                poller_factory=poller_factory,
                watch=watch,
            )
        except ReplayError:
            continue  # lost a race; reload and redispatch by the now-current state
    return ledger.get(record) or record


def _dispatch(
    ledger: OperationLedger,
    stored: LedgerRecord,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    poller_factory: PollerFactory,
    watch: OperationWatch | None,
) -> LedgerRecord:
    """Single state-dispatch pass over `stored` (the freshly-read record). May raise
    `ReplayError` from any ledger CAS; `run_operation`'s loop reloads and retries."""
    if stored.state in (OperationState.COMPLETED, OperationState.FAILED):
        return stored

    if stored.state is OperationState.IN_PROGRESS:
        adopted = ledger.resume(
            stored.runbook_id, stored.run_id, stored.stage, stored.resource_id,
            fencing_token=fencing_token,
        )
        if adopted is None:
            return ledger.get(record) or stored
        return _resume(
            ledger, adopted,
            fencing_token=fencing_token,
            desired_state=desired_state,
            observe=observe,
            begin=begin,
            poller_factory=poller_factory,
            watch=watch,
        )

    # INTENDED: a strictly-greater lease first adopts the record so begin()'s exact-
    # token check passes. A crash after record_intent but before begin() otherwise
    # strands the record under the old token, and the higher-fence takeover would
    # FenceError at begin(). Equal token / non-INTENDED record -> no-op.
    rebound = ledger.rebind_intent(
        stored.runbook_id,
        stored.run_id,
        stored.stage,
        stored.resource_id,
        fencing_token=fencing_token,
    )
    if rebound is not None:
        stored = rebound
    # observe, move to IN_PROGRESS, then reconcile or invoke.
    current = observe()
    stored = ledger.begin(stored, fencing_token=fencing_token)
    if desired_state is not None and current == desired_state:
        return _complete_or_fail(
            ledger, stored, current, fencing_token=fencing_token
        )
    # The mirror of the guard below: a verifiable irreversible op (desired_state is
    # not None) MUST carry a recorded objective. A torn or legacy row deserialises a
    # missing property to None (`tablestore._opt_str`), and completing on None skips
    # post-condition verification entirely — so issue nothing and fail closed.
    if (
        stored.stage.irreversible
        and desired_state is not None
        and stored.expected_post_condition is None
    ):
        return ledger.fail(
            stored,
            fencing_token=fencing_token,
            post_condition=(
                "pre-invoke-guard: irreversible record has no recorded "
                f"expected_post_condition for desired {desired_state!r}"
            ),
        )
    if (
        stored.stage.irreversible
        and stored.expected_post_condition is not None
        and stored.expected_post_condition != desired_state
    ):
        return ledger.fail(
            stored,
            fencing_token=fencing_token,
            post_condition=(
                f"pre-invoke-guard: desired {desired_state!r} != "
                f"expected {stored.expected_post_condition!r}"
            ),
        )
    return _invoke(
        ledger, stored, fencing_token=fencing_token, desired_state=desired_state,
        observe=observe, begin=begin, watch=watch,
    )


def _invoke(
    ledger: OperationLedger,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    watch: OperationWatch | None,
) -> LedgerRecord:
    try:
        poller = begin()
    except PreIssuanceFailure as exc:
        # Provably never issued. The record is already IN_PROGRESS with no token (the
        # caller moved it there before this call), which no resume can re-attach to --
        # it would strand the account INDETERMINATE for the life of the run_id.
        # Return it to INTENDED so a retry re-invokes cleanly, then let the exception
        # carry the retryable classification up to the outcome layer.
        ledger.reopen(
            record,
            fencing_token=fencing_token,
            reason=f"pre-issuance failure, operation not issued: {exc}",
        )
        raise
    except Exception as exc:
        # Unclassified: the request may or may not have reached the provider, so
        # the record stays IN_PROGRESS (never FAILED, never re-issued). Store the
        # reason on it before the exception goes up, so status shows why.
        _note_error(
            ledger, record, fencing_token=fencing_token,
            error=f"start of the operation failed, outcome unknown: {_describe(exc)}",
        )
        raise
    record = ledger.record_lro_token(
        record, fencing_token=fencing_token, lro_token=poller.continuation_token()
    )
    url = saved_operation_url(record.lro_token)
    if url is not None:
        # The stage saved an operation URL and came back without an SDK
        # poller. It may have waited for Azure itself, or it may have only
        # sent the request and left the waiting to us. Either way the same
        # routine settles it: look at the world, ask Azure, wait if needed.
        return _wait_for_azure(
            ledger, record, url,
            fencing_token=fencing_token, desired_state=desired_state,
            observe=observe, begin=begin, watch=watch, act_returned=True,
        )
    return _finalize(
        ledger, record, poller, fencing_token=fencing_token, observe=observe,
        watch=watch,
    )


def _complete_or_fail(
    ledger: OperationLedger,
    record: LedgerRecord,
    observed_post_state: str,
    *,
    fencing_token: int,
) -> LedgerRecord:
    """Complete the operation, or record FAILED if the observed post-state fails
    the recorded post-condition. Never raises `PostConditionError` — an issued or
    reconciled operation is always finalised (COMPLETED or FAILED), never left
    dangling IN_PROGRESS for a resume loop.
    """
    try:
        return ledger.complete(
            record, fencing_token=fencing_token, observed_post_state=observed_post_state
        )
    except PostConditionError as exc:
        return ledger.fail(
            record,
            fencing_token=fencing_token,
            post_condition=f"post-condition-failed: {exc}",
        )


def _finalize(
    ledger: OperationLedger,
    record: LedgerRecord,
    poller: LongRunningOperation,
    *,
    fencing_token: int,
    observe: Callable[[], str],
    watch: OperationWatch | None = None,
) -> LedgerRecord:
    try:
        poller.result()
    except ProviderTerminalFailure as exc:
        return ledger.fail(
            record, fencing_token=fencing_token, post_condition=f"lro-failed: {exc}"
        )
    except PollerTimeout as exc:
        # Local timeout: leave IN_PROGRESS (token already persisted) for a resume,
        # but say so on the record.
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=(
                "timed out waiting for the operation; it may still be running "
                f"(re-run to re-attach): {_describe(exc)}"
            ),
        )
    except Exception as exc:
        # Uncertain post-issuance failure: never mark FAILED, never re-issue.
        # Leave IN_PROGRESS (resumable) and record why, so the caller reports
        # "needs a look" with a reason rather than a bare "in progress".
        _log.warning("operation %s: outcome unknown", record.key, exc_info=exc)
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=(
                "waiting for the operation failed, outcome unknown: "
                f"{_describe(exc)}"
            ),
        )
    # The stage says it has finished. If it has a busy check and the resource
    # is still mid-change, it only STARTED something slow (Azure accepted the
    # request but gave no operation URL to save). Checking the result now
    # would fail a change that is still on its way, so wait for the resource
    # to settle first. If the run dies or runs out of time here, the next run
    # comes back to this same point through the saved "finished" token.
    _wait_while_busy(watch)
    observed_post = observe()
    return _complete_or_fail(
        ledger, record, observed_post, fencing_token=fencing_token
    )


def _wait_while_busy(watch: OperationWatch | None) -> None:
    """Wait until the resource's busy check stops saying "mid-change".

    Returns at once when there is no busy check, or it cannot tell from the start.

    Raises:
        StillRunning: The resource is still busy and the waiting time is used up.
    """
    if watch is None:
        return
    check = _BusyCheck(watch)
    while True:
        busy, detail = check.ask()
        if busy is False or not check.said_running:
            return
        if not watch.pause():
            raise StillRunning(_why_paused(detail, now_silent=busy is None))


def _describe(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _note_error(
    ledger: OperationLedger, record: LedgerRecord, *, fencing_token: int, error: str
) -> LedgerRecord:
    """Store `error` on an IN_PROGRESS record and return the updated record.

    Best effort against a concurrent writer (a lost version race returns the
    current record unchanged); a `FenceError` propagates, because it means this
    worker no longer owns the record.
    """
    try:
        return ledger.note_error(record, fencing_token=fencing_token, error=error)
    except ReplayError:
        _log.warning("could not record error on %s: %s", record.key, error)
        return ledger.get(record) or record


def _resume(
    ledger: OperationLedger,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    poller_factory: PollerFactory,
    watch: OperationWatch | None,
) -> LedgerRecord:
    # Reconcile first: observe the live world BEFORE re-attaching to the persisted token.
    # If the world already reached the objective, finalize without the token -- a completed
    # irreversible op must be reportable even when its LRO handle is stale/unreadable, and a
    # flaky token resume must never mask a done operation. An UNVERIFIABLE op
    # (desired_state=None) has no objective to observe, so it always goes to the token.
    current = observe()
    url = saved_operation_url(record.lro_token)
    # Except for a stage whose act only starts the work (a child Automation
    # job): its job is waited for first, so the next stage never overlaps it.
    # `_wait_for_azure` asks the check once the job has ended.
    starts_only = watch is not None and watch.act_only_starts and url is not None
    if desired_state is not None and current == desired_state and not starts_only:
        return _complete_or_fail(
            ledger, record, current, fencing_token=fencing_token
        )

    # Not yet at desired: re-attach to an in-flight operation via its persisted token --
    # never re-issue.
    if record.lro_token is not None and url is None:
        # An SDK poller's own token (or a "finished" marker): the poller knows
        # how to wait.
        poller = poller_factory.resume(record.lro_token)
        return _finalize(
            ledger, record, poller, fencing_token=fencing_token, observe=observe,
            watch=watch,
        )

    # From here the record has either a saved operation URL, or nothing at all.
    #
    # Irreversible stages MUST NOT be re-invoked. So find out what Azure is
    # doing: ask the saved URL, or failing that the resource's busy check. If
    # Azure is still working, wait. This is the difference between "Azure is
    # still failing over" and "the request never landed".
    #
    # A reversible stage with no URL is simply run again, as before. With a
    # URL it is waited for too: starting a second copy of a change that is
    # still in flight helps nobody.
    if url is not None or record.stage.irreversible:
        return _wait_for_azure(
            ledger, record, url,
            fencing_token=fencing_token, desired_state=desired_state,
            observe=observe, begin=begin, watch=watch, act_returned=False,
        )

    # Reversible stage: ordinary retry is safe.
    return _invoke(
        ledger, record, fencing_token=fencing_token, desired_state=desired_state,
        observe=observe, begin=begin, watch=watch,
    )


# What looking at Azure came to. "settled" is the busy check saying the resource
# is not changing; unlike "succeeded" it says nothing about how the change went.
# "stuck" is work that will not finish without a person (a Suspended job).
# "unread" is a saved URL that could not be asked (throttled, no connection);
# "unknown" is having nothing that could answer: no URL Azure still knows, and
# no busy check.
_SUCCEEDED, _FAILED, _STUCK, _SETTLED, _UNREAD, _UNKNOWN = (
    "succeeded", "failed", "stuck", "settled", "unread", "unknown")

_FINAL = {Progress.SUCCEEDED: _SUCCEEDED, Progress.FAILED: _FAILED,
          Progress.STUCK: _STUCK}

# How many looks in a row without an answer it takes to believe there is none. One
# throttled or dropped request must not settle a stage, or end a wait.
_LOOKS_WITHOUT_ANSWER = 3


class _BusyCheck:
    """The resource's busy check, and what it has said so far in this wait."""

    def __init__(self, watch: OperationWatch) -> None:
        self._ask = watch.busy
        self.failures = 0  # in a row; cleared by the caller when the URL answers
        self.said_running = False

    def ask(self, *, url_is_silent: bool = False) -> tuple[bool | None, str | None]:
        """Its answer (None: it cannot tell), and why it failed, if it did.

        A failure is "cannot tell" while the saved URL is silent too: both ask
        Azure, so both fail when Azure is out of reach. It is also forgiven for a
        few looks once the check has said "running". Any other time it is an
        error, because the check may be the only witness there is.
        """
        try:
            busy = self._ask()
        except (LeaseLostError, BadBusyAnswer):
            raise
        except Exception as exc:
            self.failures += 1
            passing = self.said_running and self.failures < _LOOKS_WITHOUT_ANSWER
            if not url_is_silent and not passing:
                raise
            return None, f"the busy check failed: {_describe(exc)}"
        self.failures = 0
        self.said_running = self.said_running or busy is True
        return busy, None


def _silence_is_believed(
    url: Progress | None, *, looks: int, idle: bool,
    url_said_running: bool, busy_said_running: bool,
) -> bool:
    """Whether to stop waiting after `looks` looks in a row at which nothing said
    that Azure is working on the step.

    `url` is what the saved URL gave: UNKNOWN (it could not be asked), GONE, or
    None when there is no URL to ask. `idle` is the busy check saying so; if it is
    False, the check could not tell.
    """
    enough = looks >= _LOOKS_WITHOUT_ANSWER
    if url is Progress.UNKNOWN:
        # "Idle" does not outweigh it: the resource may not show the change yet.
        return enough and not url_said_running and (idle or not busy_said_running)
    if url is Progress.GONE:
        return idle or (enough and not busy_said_running)
    assert url is None, url
    return idle or not busy_said_running


def _look_until_settled(
    url: str | None, watch: OperationWatch | None
) -> tuple[str, str | None]:
    """Look at Azure, waiting between looks, until it is no longer working on the
    step. Returns what that came to, and Azure's own words if there are any.

    The saved URL is the best witness: it speaks for this very request. The busy
    check only knows about the resource.

    Raises:
        StillRunning: The waiting time is used up, and Azure was working when it
            last answered.
    """
    if watch is None:
        return _UNKNOWN, None
    check = _BusyCheck(watch)
    url_said_running = False
    looks = 0  # in a row, at which nothing said "running"
    while True:
        status = watch.poll(url) if url is not None and watch.poll is not None else None
        progress = status.progress if status is not None else None
        detail = status.detail if status is not None else None
        if progress in _FINAL:
            return _FINAL[progress], detail
        no_answer = _UNREAD if progress is Progress.UNKNOWN else _UNKNOWN
        if progress is Progress.RUNNING:
            url_said_running = True
            looks = 0
            check.failures = 0
        else:
            busy, trouble = check.ask(url_is_silent=progress is Progress.UNKNOWN)
            detail = "; ".join(filter(None, (detail, trouble))) or None
            looks = 0 if busy is True else looks + 1
            if looks and _silence_is_believed(
                    progress, looks=looks, idle=busy is False,
                    url_said_running=url_said_running,
                    busy_said_running=check.said_running):
                return (_SETTLED if busy is False else no_answer), detail
        # Wait one interval and look again, until the time allowed runs out.
        if not watch.pause():
            if url_said_running or check.said_running:
                raise StillRunning(_why_paused(detail, now_silent=looks > 0))
            # Never heard that it is working, and no time to ask again. Say so
            # now: with a short limit every run would end here, "paused" for ever.
            return no_answer, detail


def _why_paused(detail: str | None, *, now_silent: bool) -> str:
    more = f" ({detail})" if detail else ""
    if not now_silent:
        return (f"Azure is still working on this step{more}. Nothing is wrong: "
                "run the same run id again to keep waiting")
    return ("Azure was still working on this step when it last answered; since "
            f"then it could not be asked{more}. Run the same run id again to "
            "keep waiting")


def _wait_for_azure(
    ledger: OperationLedger,
    record: LedgerRecord,
    url: str | None,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    watch: OperationWatch | None,
    act_returned: bool,
) -> LedgerRecord:
    """Settle a stage that was started: wait while Azure works, then record
    how it ended. Never starts an irreversible stage again.

    `url` is the saved operation URL, if there is one. `act_returned` is True
    when the stage's own code came back without error on THIS run (so its word
    counts as evidence), False when an earlier run died part way.

    Raises:
        StillRunning: The waiting time is used up and Azure has not finished, or
            could not be asked.
    """
    def complete() -> LedgerRecord:
        return _complete_or_fail(ledger, record, observe(), fencing_token=fencing_token)

    starts_only = watch is not None and watch.act_only_starts

    # The stage's own code just returned and the world is already as desired:
    # done, without troubling Azure. (On a resume the caller has already looked.)
    # Not for a stage whose act only starts the work: its job is still
    # running, and the next stage must not begin until it has ended.
    if (act_returned and not starts_only and desired_state is not None
            and observe() == desired_state):
        return _complete_or_fail(
            ledger, record, desired_state, fencing_token=fencing_token)

    what, detail = _look_until_settled(url, watch)
    if what == _FAILED:
        # Azure's own verdict on this very request.
        return ledger.fail(
            record, fencing_token=fencing_token,
            post_condition=f"operation-failed: {detail or 'Azure reported a failure'}",
        )
    if what == _STUCK:
        # Work that waits for a person (a Suspended job). It is neither
        # running nor finished, so the stage stays IN_PROGRESS with the
        # reason saved, and nothing is started again: once a person resumes
        # or stops it, the same run_id picks it up from here.
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=detail or "the operation is waiting for a person")
    if what == _SUCCEEDED:
        # Azure says done. The stage's check still has the last word: if it
        # does not show the desired state, the stage is marked failed.
        return complete()
    if what == _UNREAD and not starts_only:
        # The URL could not be asked, and no busy check could stand in for it.
        # Azure may well be working on it, so a check that does not show the
        # change yet proves nothing: never mark it failed for that, and never
        # send it again. With nothing to check, Azure's word is the only
        # evidence there is, so it is not called done without it either.
        if desired_state is not None and observe() == desired_state:
            return _complete_or_fail(
                ledger, record, desired_state, fencing_token=fencing_token)
        return _note_unread(ledger, record, url, detail, fencing_token=fencing_token)
    if act_returned:
        # No verdict from Azure, but the stage's own code returned without
        # error on this run, which has always counted as "it did its work".
        # The check decides, exactly as for a stage that saved no URL.
        # A stage whose act only STARTS the work is different: its act
        # returning says nothing about how the work went. Without a verdict
        # it stays IN_PROGRESS with the reason saved, and the same run_id
        # asks again next time.
        if not starts_only:
            return complete()
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=("the child job was started but how it is going could not be "
                   "read" + (f": {detail}" if detail else "")))
    if what == _SETTLED:
        # An earlier run died, and the resource is not changing now. Look once
        # more: the change may have landed between the first look and this one.
        if desired_state is not None and observe() == desired_state:
            return _complete_or_fail(
                ledger, record, desired_state, fencing_token=fencing_token)
        if not record.stage.irreversible:
            return _invoke(  # reversible: simply try again
                ledger, record, fencing_token=fencing_token,
                desired_state=desired_state, observe=observe, begin=begin, watch=watch,
            )
        # Nothing is in flight and the change is not there. It was refused,
        # rolled back or never arrived, and nothing here can tell which, so a
        # person decides whether to try again.
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=(
                "the step was started, Azure is not working on it now, and the "
                "change is not there (it was refused, rolled back or never "
                "arrived)"
            ),
        )
    # Unread or unknown. A reversible step is simply tried again, unless Azure
    # has it and could not be asked: then it may still be working on it.
    if not record.stage.irreversible and what != _UNREAD:
        return _invoke(
            ledger, record, fencing_token=fencing_token,
            desired_state=desired_state, observe=observe, begin=begin, watch=watch,
        )
    if url is not None:
        return _note_unread(ledger, record, url, detail, fencing_token=fencing_token)
    if record.last_error is not None:
        return record  # keep the original reason
    return _note_error(
        ledger, record, fencing_token=fencing_token,
        error=(
            "the step was started but no handle to it was saved (the worker "
            "probably stopped mid-step)"
        ),
    )


def _note_unread(
    ledger: OperationLedger, record: LedgerRecord, url: str | None,
    detail: str | None, *, fencing_token: int,
) -> LedgerRecord:
    """Leave the stage IN_PROGRESS, saying that Azure could not tell how it went."""
    if url is not None and is_automation_job_url(url):
        # A child job's name is saved BEFORE the job is created, so a saved
        # name alone does not prove the job exists. Either way it is never
        # created a second time by itself.
        what = ("a child job was asked for (its name is saved) but Azure could "
                "not say how it went")
    else:
        what = ("Azure accepted the request (its operation URL is saved) but "
                "could not be asked how it went")
    return _note_error(ledger, record, fencing_token=fencing_token,
                       error=what + (f": {detail}" if detail else ""))
