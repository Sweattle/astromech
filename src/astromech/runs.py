"""Run record: one durable row per run, so a caller can ask "how is run X doing?".

The ledger records each stage's operation; the run record records the run as a
whole: which runbook, which resource and parameters, who started it, the overall
state, the stage it is on, the last error, and the fingerprint of the runbook's
code when the run began (see `versioning`). It is keyed ``runbook_id | run_id``. Approvals are kept apart, in `approvals.ApprovalLog`,
so the identity that runs a runbook cannot approve its own gates.

Writes are version compare-and-set (like the ledger). Writes made under a lease
are also fenced: the record remembers the highest fencing token that wrote it,
and a worker holding a lower token is refused, so a worker that lost its lease
cannot overwrite the status the new holder reports.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, unique
from types import MappingProxyType
from typing import Callable, Mapping, Protocol

from .approvals import Approval
from .clock import Clock
from .ledger import FenceError
from .models import UnknownStageError

# How many times a run-record write reloads and retries after losing a version
# race (for example a `reopen` written while a runner updates the state).
_MAX_CAS_RETRIES = 5


class RunError(Exception):
    """Base class for run-record failures."""


class RunMismatchError(RunError):
    """A `run_id` was reused with a different resource or different parameters."""


class RunConflictError(RunError):
    """A run-record write kept losing its compare-and-set race."""


class UnknownRunError(RunError):
    """No run record exists for the requested `runbook_id | run_id`."""


@unique
class RunState(Enum):
    """The overall state of a run."""

    RUNNING = "running"
    WAITING_FOR_APPROVAL = "waiting-for-approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"  # needs an operator to look before re-running
    PAUSED = "paused"  # someone asked it to stop between two stages


def run_key(runbook_id: str, run_id: str) -> str:
    """The run-record key, ``runbook_id|run_id``. `|` is reserved in both parts."""
    for name, value in (("runbook_id", runbook_id), ("run_id", run_id)):
        if "|" in value:
            raise ValueError(f"run key component {name} must not contain '|': {value!r}")
        if not value:
            raise ValueError(f"run key component {name} must not be empty")
    return f"{runbook_id}|{run_id}"


@dataclass(frozen=True)
class RunRecord:
    """An immutable snapshot of one run."""

    runbook_id: str
    run_id: str
    resource_id: str
    started_by: str
    state: RunState
    parameters: Mapping[str, str] = field(default_factory=dict)
    current_stage: str | None = None
    last_error: str | None = None
    fencing_token: int = 0
    version: int = 0  # the row's compare-and-set counter, not the runbook's version
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # The pin: the runbook's fingerprint when the run began (None on a run made
    # before pins existed; the next run sets it), the author's label, and
    # shortened per-source hashes used only to say what changed.
    runbook_version: str | None = None
    runbook_label: str | None = None
    runbook_sources: Mapping[str, str] = field(default_factory=dict)
    # Who asked for a pause, if anyone has since the run last began going.
    pause_asked_by: str | None = None
    # For a run started from a runbook set: the trip through the set it is part
    # of, and the environment that trip began with.
    trip: str | None = None
    environment: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))
        object.__setattr__(
            self, "runbook_sources", MappingProxyType(dict(self.runbook_sources))
        )

    @property
    def key(self) -> str:
        """The canonical run key for this record."""
        return run_key(self.runbook_id, self.run_id)


def describe_pause(run: RunRecord) -> str:
    """Why a paused run stopped, and what to do about it."""
    return f"{run.pause_asked_by} asked for a pause; run it again to carry on"


def describe_failed(stage: Mapping[str, object]) -> str:
    """Why running again doesn't retry a stage saved as failed, and what does. `stage`
    is its row in the `status` result."""
    text = (f'The failure is saved, so running again stops at "{stage["id"]}" until someone '
            "reopens it. Check what it changed and fix the cause first.")
    if stage["reversibility"] in ("irreversible", "point-of-no-return"):
        text += " It can't be undone, so reopening it also needs --confirm-irreversible."
    return text


class RunStore(Protocol):
    """Same conditional-write shape as `LedgerStore`: atomic insert plus a
    version compare-and-set update."""

    def get(self, key: str) -> RunRecord | None:
        """Return the stored run for `key`, or None if absent."""
        ...

    def put_if_absent(self, record: RunRecord) -> bool:
        """Insert `record`. Return True if inserted, False if the key exists."""
        ...

    def update(self, record: RunRecord, *, expected_version: int) -> bool:
        """Replace the stored run only if its version still equals
        `expected_version`. Return True on success, False on a mismatch."""
        ...


class RunLog:
    """Creates, reads and updates run records over a `RunStore`."""

    def __init__(self, store: RunStore, clock: Clock) -> None:
        self._store = store
        self._clock = clock

    def get(self, runbook_id: str, run_id: str) -> RunRecord | None:
        """Return the run record, or None if the run was never started."""
        return self._store.get(run_key(runbook_id, run_id))

    def open(
        self,
        *,
        runbook_id: str,
        run_id: str,
        resource_id: str,
        parameters: Mapping[str, str],
        started_by: str,
        runbook_version: str | None = None,
        runbook_label: str | None = None,
        runbook_sources: Mapping[str, str] | None = None,
        trip: str | None = None,
        environment: str | None = None,
    ) -> RunRecord:
        """Create the run record, or return the existing one for a re-run.

        A new run is pinned to `runbook_version`. An existing run keeps the pin
        it has: comparing it with the runbook as it is now is the Runner's job.

        A re-run must target the same resource with the same parameters: a `run_id`
        names one piece of work, and silently reusing it for different work would
        let the ledger treat new work as already done.

        Raises:
            RunMismatchError: If the run exists with a different resource or parameters.
        """
        now = self._clock.now()
        record = RunRecord(
            runbook_id=runbook_id,
            run_id=run_id,
            resource_id=resource_id,
            started_by=started_by,
            state=RunState.RUNNING,
            parameters=parameters,
            created_at=now,
            updated_at=now,
            runbook_version=runbook_version,
            runbook_label=runbook_label,
            runbook_sources=runbook_sources or {},
            trip=trip,
            environment=environment,
        )
        if self._store.put_if_absent(record):
            return record
        existing = self._store.get(record.key)
        if existing is None:  # vanished between insert and read; very unlikely
            raise RunConflictError(f"run {record.key} contended")
        if trip is not None and existing.trip != trip:
            raise RunMismatchError(
                f"run {record.key} isn't part of trip {trip!r}; use a new run_id")
        if existing.resource_id != resource_id or dict(existing.parameters) != dict(parameters):
            raise RunMismatchError(
                f"run {record.key} already exists for resource "
                f"{existing.resource_id!r} with different parameters; use a new run_id"
            )
        return existing

    def _write(
        self,
        runbook_id: str,
        run_id: str,
        change: Callable[[RunRecord], RunRecord],
        *,
        fencing_token: int | None,
    ) -> RunRecord:
        key = run_key(runbook_id, run_id)
        for _ in range(_MAX_CAS_RETRIES):
            stored = self._store.get(key)
            if stored is None:
                raise UnknownRunError(f"no run {key}")
            if fencing_token is not None and fencing_token < stored.fencing_token:
                raise FenceError(
                    f"stale fencing token {fencing_token} for run {key} "
                    f"(written by {stored.fencing_token})"
                )
            updated = replace(
                change(stored),
                version=stored.version + 1,
                updated_at=self._clock.now(),
            )
            if fencing_token is not None:
                updated = replace(updated, fencing_token=fencing_token)
            if self._store.update(updated, expected_version=stored.version):
                return updated
        raise RunConflictError(f"run {key}: too many concurrent updates")

    def set_state(
        self,
        runbook_id: str,
        run_id: str,
        *,
        fencing_token: int,
        state: RunState,
        current_stage: str | None,
        last_error: str | None,
    ) -> RunRecord:
        """Fenced update of the run's state, current stage and last error.

        Raises:
            FenceError: If a newer lease has already written this run.
        """
        return self._write(
            runbook_id,
            run_id,
            lambda r: replace(
                r, state=state, current_stage=current_stage, last_error=last_error
            ),
            fencing_token=fencing_token,
        )

    def ask_pause(
        self, runbook_id: str, run_id: str, asked_by: str | None,
        *, fencing_token: int | None = None,
    ) -> RunRecord:
        """Ask a run to stop before its next stage, or take that back (None).

        Anyone may ask, so this needs no lease: the worker looks for it between
        stages, and a stage that is going always finishes.
        """
        return self._write(
            runbook_id, run_id, lambda r: replace(r, pause_asked_by=asked_by),
            fencing_token=fencing_token,
        )

    def pin(
        self,
        runbook_id: str,
        run_id: str,
        *,
        fencing_token: int,
        runbook_version: str,
        runbook_label: str | None,
        runbook_sources: Mapping[str, str],
    ) -> RunRecord:
        """Fenced update of the run's runbook pin: set it on a run that has
        none, or move it once an approver has accepted a change.

        Raises:
            FenceError: If a newer lease has already written this run.
        """
        return self._write(
            runbook_id,
            run_id,
            lambda r: replace(
                r, runbook_version=runbook_version, runbook_label=runbook_label,
                runbook_sources=runbook_sources,
            ),
            fencing_token=fencing_token,
        )


__all__ = [
    "Approval",
    "RunConflictError",
    "RunError",
    "RunLog",
    "RunMismatchError",
    "RunRecord",
    "RunState",
    "RunStore",
    "UnknownRunError",
    "UnknownStageError",
    "describe_failed",
    "describe_pause",
    "run_key",
]
