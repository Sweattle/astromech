"""Approvals: who approved a gated stage of a run, kept apart from everything else.

An approval lives in its own store, not on the run record, so the two can have
different owners. The identity that *runs* a runbook needs to read approvals
but must not be able to write one, or a run could approve its own gate. The
identity that *approves* needs to write them. Give each identity its own
credential and grant (see ``docs/core-spine-components.md``, "Approvals"), and
a gate then holds even against a changed pipeline.

Astromech does not decide who approved. The caller says so (``approve --by``)
and points at its own evidence (``--evidence``, for example the pipeline's
approval record). What Astromech guarantees is that the approval is recorded
once, never changed, checked against the runbook's declared gates, and audited.

Approvals are insert-only: the first approval for a stage of a run stands.
Approving it again returns the approval that is already there.

The same store holds repins. A run is pinned to the fingerprint of its runbook's
code (see `versioning`), and the Runner refuses to continue once that code has
changed. A `Repin` is an approver accepting one such change, from one
fingerprint to another, for one run. It is kept here for the same reason an
approval is: the identity that runs a runbook must not be able to wave its own
code change through. Repins are stored under reserved keys no stage id can
take, so they never show up as stage approvals.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Protocol

from .clock import Clock
from .models import RunbookDefinition


@dataclass(frozen=True)
class Approval:
    """A recorded approval for one gated stage of one run."""

    stage_id: str
    approved_by: str
    reference: str = ""  # the caller's evidence: an approval record URL, a ticket id
    approved_at: datetime | None = None  # stamped by `ApprovalLog` when recorded


# A repin is stored as an approval row whose stage id is "@repin:<from>:<to>".
# Stage ids are lowercase letters, digits and "-", so this can never collide.
_REPIN = "@repin:"


@dataclass(frozen=True)
class Repin:
    """An approver's acceptance that one run may continue on changed runbook code."""

    from_version: str  # the fingerprint the run was pinned to
    to_version: str  # the fingerprint it may continue with
    approved_by: str
    reason: str
    approved_at: datetime | None = None  # stamped by `ApprovalLog` when recorded

    @property
    def key(self) -> str:
        """Short name for this repin, used as its audit reference."""
        return f"repin|{self.from_version[:12]}|{self.to_version[:12]}"


class ApprovalStore(Protocol):
    """Insert-only storage for approvals, one per ``(runbook_id, run_id, stage)``."""

    def insert(self, runbook_id: str, run_id: str, approval: Approval) -> bool:
        """Store `approval`. Return False (and change nothing) if that stage of
        that run already has one."""
        ...

    def list(self, runbook_id: str, run_id: str) -> list[Approval]:
        """Every approval recorded for the run (empty if none, or no store yet)."""
        ...


@dataclass(frozen=True)
class RecordedApproval:
    """What `ApprovalLog.record` did: the approval that stands, and whether this
    call is the one that recorded it."""

    approval: Approval
    created: bool


@dataclass(frozen=True)
class RecordedRepin:
    """What `ApprovalLog.record_repin` did: the repin that stands, and whether
    this call is the one that recorded it."""

    repin: Repin
    created: bool


def _as_repin(row: Approval) -> Repin | None:
    if not row.stage_id.startswith(_REPIN):
        return None
    old, _, new = row.stage_id[len(_REPIN):].partition(":")
    return Repin(old, new, approved_by=row.approved_by, reason=row.reference,
                 approved_at=row.approved_at)


class ApprovalLog:
    """Records and reads approvals over an `ApprovalStore`."""

    def __init__(self, store: ApprovalStore, clock: Clock) -> None:
        self._store = store
        self._clock = clock

    def record(
        self, runbook: RunbookDefinition, run_id: str, approval: Approval
    ) -> RecordedApproval:
        """Record an approval for one gated stage of a run.

        Raises:
            UnknownStageError: If the runbook declares no such stage.
            ValueError: If the stage is not gated, or no approver is named.
        """
        stage = runbook.stage(approval.stage_id)
        if not stage.gated:
            raise ValueError(
                f"stage {stage.value!r} of runbook {runbook.runbook_id!r} is not gated"
            )
        if not approval.approved_by.strip():
            raise ValueError("an approval must name who approved it")
        stamped = replace(
            approval,
            stage_id=stage.value,
            approved_at=approval.approved_at or self._clock.now(),
        )
        if self._store.insert(runbook.runbook_id, run_id, stamped):
            return RecordedApproval(stamped, created=True)
        existing = self.get(runbook.runbook_id, run_id).get(stage.value)
        if existing is None:  # vanished between insert and read; very unlikely
            raise RuntimeError(f"approval for {stage.value!r} of run {run_id!r} contended")
        return RecordedApproval(existing, created=False)

    def get(self, runbook_id: str, run_id: str) -> Mapping[str, Approval]:
        """The run's approvals, by stage id."""
        return MappingProxyType(
            {a.stage_id: a for a in self._store.list(runbook_id, run_id)
             if not a.stage_id.startswith("@")}
        )

    def find(self, runbook_id: str, run_id: str, stage_id: str) -> Approval | None:
        """The approval for one stage of a run, or None."""
        return self.get(runbook_id, run_id).get(stage_id)

    def record_repin(self, runbook_id: str, run_id: str, repin: Repin) -> RecordedRepin:
        """Record that `run_id` may continue from `from_version` on `to_version`.

        Raises:
            ValueError: If no approver or reason is given, or nothing changed.
        """
        if not repin.approved_by.strip():
            raise ValueError("a repin must name who accepted the change")
        if not repin.reason.strip():
            raise ValueError("a repin must say why the change is accepted")
        if not repin.from_version or not repin.to_version:
            raise ValueError("a repin needs both fingerprints")
        if repin.from_version == repin.to_version:
            raise ValueError("a repin needs two different fingerprints")
        stamped = replace(repin, approved_at=repin.approved_at or self._clock.now())
        row = Approval(
            f"{_REPIN}{stamped.from_version}:{stamped.to_version}",
            approved_by=stamped.approved_by, reference=stamped.reason,
            approved_at=stamped.approved_at,
        )
        if self._store.insert(runbook_id, run_id, row):
            return RecordedRepin(stamped, created=True)
        existing = self.find_repin(
            runbook_id, run_id, stamped.from_version, stamped.to_version)
        if existing is None:  # vanished between insert and read; very unlikely
            raise RuntimeError(f"repin of run {run_id!r} contended")
        return RecordedRepin(existing, created=False)

    def repins(self, runbook_id: str, run_id: str) -> tuple[Repin, ...]:
        """Every repin recorded for the run, oldest first."""
        found = [r for r in map(_as_repin, self._store.list(runbook_id, run_id))
                 if r is not None]
        return tuple(sorted(found, key=lambda r: (str(r.approved_at), r.key)))

    def find_repin(
        self, runbook_id: str, run_id: str, from_version: str, to_version: str
    ) -> Repin | None:
        """The repin that accepts exactly this change for this run, or None."""
        for repin in self.repins(runbook_id, run_id):
            if (repin.from_version, repin.to_version) == (from_version, to_version):
                return repin
        return None


__all__ = [
    "Approval",
    "ApprovalLog",
    "ApprovalStore",
    "RecordedApproval",
    "RecordedRepin",
    "Repin",
]
