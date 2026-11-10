"""Idempotent operation ledger — the crash-safe logbook for operations.

Every meaningful operation is recorded as intent before it runs and transitioned
through its lifecycle (`INTENDED → IN_PROGRESS → COMPLETED | FAILED`) so a
crashed worker can resume without re-running an irreversible step. Writes are
fenced (token) and version-checked (compare-and-set) to prevent lost updates and
stale-holder mutation. See ``docs/core-spine-components.md`` for the overview and
``docs/api-reference.md`` for the full reference.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from .clock import Clock
from .models import OperationState, Stage


class LedgerError(Exception):
    """Base class for all operation-ledger failures."""


class ReplayError(LedgerError):
    """Operation already recorded, or not in the expected state / version."""


class FenceError(LedgerError):
    """Caller presented a fencing token that does not hold this record."""


class PostConditionError(LedgerError):
    """Observed post-state did not match the recorded expected post-condition."""


def ledger_key(runbook_id: str, run_id: str, stage: Stage, resource_id: str) -> str:
    """The one and only ledger key format: ``runbook_id|run_id|stage|resource_id``.

    Reused by the record property, the read helpers, and every store
    implementation. The runbook id is part of the key so two runbooks that share a
    `run_id` and a stage name never write the same row. The `|` separator is
    reserved: reject it in every free-form component so distinct operations can
    never collide onto the same key (a collision would mis-fence / mis-replay)."""
    for field, value in (
        ("runbook_id", runbook_id),
        ("run_id", run_id),
        ("resource_id", resource_id),
    ):
        if "|" in value:
            raise ValueError(
                f"ledger key component {field} must not contain '|': {value!r}"
            )
    return f"{runbook_id}|{run_id}|{stage.value}|{resource_id}"


@dataclass(frozen=True)
class LedgerRecord:
    """An immutable snapshot of one operation's state in the ledger.

    Identified by `key` (`runbook_id | run_id | stage | resource_id`). `version` increments
    on every transition and drives the store's compare-and-set. `fencing_token`
    is the lease token that owns the record.
    """

    runbook_id: str
    run_id: str
    stage: Stage
    resource_id: str
    intent: str
    fencing_token: int
    state: OperationState
    version: int = 0
    observed_pre_state: str | None = None
    expected_post_condition: str | None = None
    post_condition: str | None = None
    artifact_digest: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    lro_token: str | None = None
    # Why the operation is stuck or failed, in words, if anything went wrong that
    # did not end the record (an exception while waiting on it, a local timeout).
    # Cleared when the operation completes. See `OperationLedger.note_error`.
    last_error: str | None = None

    @property
    def key(self) -> str:
        """The canonical ledger key for this record."""
        return ledger_key(self.runbook_id, self.run_id, self.stage, self.resource_id)


class LedgerStore(Protocol):
    """`update` is a version-CAS: it applies only if the stored record is still
    at `expected_version`. The Azure Table impl maps `version` to the
    entity ETag and `update` to an If-Match merge (HTTP 412 => False)."""

    def get(self, key: str) -> LedgerRecord | None:
        """Return the stored record for `key`, or None if absent."""
        ...

    def put_if_absent(self, record: LedgerRecord) -> bool:
        """Insert `record`. Return True if inserted, False if the key exists."""
        ...

    def update(self, record: LedgerRecord, *, expected_version: int) -> bool:
        """Version-CAS write.

        Replace the stored record only if its version still equals
        `expected_version`. Return True on success, False on a version mismatch.
        """
        ...


class OperationLedger:
    """Records and transitions operations so they are safe to retry.

    Backed by a `LedgerStore` (conditional writes) and a `Clock`. Callers record
    intent once, then drive the record through `begin` / `complete` / `fail`,
    presenting their fencing token on every transition. `resume` re-adopts an
    abandoned in-progress record after a crash.
    """

    def __init__(self, store: LedgerStore, clock: Clock) -> None:
        self._store = store
        self._clock = clock

    def record_intent(
        self,
        *,
        runbook_id: str,
        run_id: str,
        stage: Stage,
        resource_id: str,
        intent: str,
        fencing_token: int,
        observed_pre_state: str | None,
        expected_post_condition: str | None = None,
    ) -> LedgerRecord:
        """Record a new operation as `INTENDED` before it runs (idempotent).

        The first writer for a given key wins; a duplicate key means the
        operation was already recorded, which is treated as a replay.

        Args:
            runbook_id: The runbook the operation belongs to.
            run_id: Identifier of the overall run.
            stage: The stage this operation belongs to.
            resource_id: The resource the operation targets.
            intent: Human-readable description of what is about to happen.
            fencing_token: The caller's current lease token; recorded as the
                owning token for this operation.
            observed_pre_state: The pre-action state the caller observed, if any.
            expected_post_condition: The state expected after success, verified by
                `complete`. Optional.

        Returns:
            The newly created `LedgerRecord` in state `INTENDED`.

        Raises:
            ReplayError: If an operation with the same key already exists.
        """
        now = self._clock.now()
        record = LedgerRecord(
            runbook_id=runbook_id,
            run_id=run_id,
            stage=stage,
            resource_id=resource_id,
            intent=intent,
            fencing_token=fencing_token,
            state=OperationState.INTENDED,
            version=0,
            observed_pre_state=observed_pre_state,
            expected_post_condition=expected_post_condition,
            created_at=now,
            updated_at=now,
        )
        if not self._store.put_if_absent(record):
            existing = self._store.get(record.key)
            state = existing.state.value if existing else "unknown"
            raise ReplayError(
                f"operation {record.key} already recorded (state={state})"
            )
        return record

    def _require_fence(self, record: LedgerRecord, fencing_token: int) -> None:
        if fencing_token != record.fencing_token:
            raise FenceError(
                f"stale fencing token {fencing_token} for {record.key} "
                f"(held by {record.fencing_token})"
            )

    def _transition(
        self,
        record: LedgerRecord,
        *,
        new_state: OperationState,
        post_condition: str | None = None,
        artifact_digest: str | None = None,
    ) -> LedgerRecord:
        updated = replace(
            record,
            state=new_state,
            version=record.version + 1,
            updated_at=self._clock.now(),
            post_condition=post_condition,
            artifact_digest=artifact_digest,
            last_error=(
                None if new_state is OperationState.COMPLETED else record.last_error
            ),
        )
        if not self._store.update(updated, expected_version=record.version):
            raise ReplayError(
                f"cannot move {record.key} to {new_state.value}: "
                "concurrent modification (version mismatch)"
            )
        return updated

    def _stored_or_record(self, record: LedgerRecord) -> LedgerRecord:
        return self._store.get(record.key) or record

    def get(self, record: LedgerRecord) -> LedgerRecord | None:
        """Return the currently stored record for `record`'s key, or None."""
        return self._store.get(record.key)

    def begin(self, record: LedgerRecord, *, fencing_token: int) -> LedgerRecord:
        """Transition an `INTENDED` operation to `IN_PROGRESS`.

        Args:
            record: The operation to begin (re-read from the store internally).
            fencing_token: The caller's lease token; must match the owning token.

        Returns:
            The updated record in state `IN_PROGRESS`.

        Raises:
            FenceError: If `fencing_token` does not hold the record.
            ReplayError: If the record is not `INTENDED`, or a concurrent
                modification changed its version.
        """
        record = self._stored_or_record(record)
        self._require_fence(record, fencing_token)
        if record.state is not OperationState.INTENDED:
            raise ReplayError(
                f"cannot begin {record.key}: state is {record.state.value}"
            )
        return self._transition(record, new_state=OperationState.IN_PROGRESS)

    def complete(
        self,
        record: LedgerRecord,
        *,
        fencing_token: int,
        observed_post_state: str,
        artifact_digest: str | None = None,
    ) -> LedgerRecord:
        """Transition an `IN_PROGRESS` operation to `COMPLETED`.

        Verifies the observed post-state against the recorded
        `expected_post_condition` (when one was set) before completing.

        Args:
            record: The operation to complete (re-read from the store internally).
            fencing_token: The caller's lease token; must match the owning token.
            observed_post_state: The state actually observed after the action.
            artifact_digest: Optional digest of any artifact produced.

        Returns:
            The updated record in state `COMPLETED`.

        Raises:
            FenceError: If `fencing_token` does not hold the record.
            PostConditionError: If `observed_post_state` does not match the
                recorded expected post-condition.
            ReplayError: If the record is not `IN_PROGRESS`, or a concurrent
                modification changed its version.
        """
        record = self._stored_or_record(record)
        self._require_fence(record, fencing_token)
        if record.state is not OperationState.IN_PROGRESS:
            raise ReplayError(
                f"cannot complete {record.key}: state is {record.state.value}"
            )
        if (
            record.expected_post_condition is not None
            and observed_post_state != record.expected_post_condition
        ):
            raise PostConditionError(
                f"{record.key}: observed {observed_post_state!r} != "
                f"expected {record.expected_post_condition!r}"
            )
        return self._transition(
            record,
            new_state=OperationState.COMPLETED,
            post_condition=observed_post_state,
            artifact_digest=artifact_digest,
        )

    def fail(
        self, record: LedgerRecord, *, fencing_token: int, post_condition: str
    ) -> LedgerRecord:
        """Transition an `IN_PROGRESS` operation to `FAILED`.

        Args:
            record: The operation to fail (re-read from the store internally).
            fencing_token: The caller's lease token; must match the owning token.
            post_condition: The observed state / reason recorded on failure.

        Returns:
            The updated record in state `FAILED`.

        Raises:
            FenceError: If `fencing_token` does not hold the record.
            ReplayError: If the record is not `IN_PROGRESS`, or a concurrent
                modification changed its version.
        """
        record = self._stored_or_record(record)
        self._require_fence(record, fencing_token)
        if record.state is not OperationState.IN_PROGRESS:
            raise ReplayError(
                f"cannot fail {record.key}: state is {record.state.value}"
            )
        return self._transition(
            record, new_state=OperationState.FAILED, post_condition=post_condition
        )

    def reopen(
        self, record: LedgerRecord, *, fencing_token: int, reason: str
    ) -> LedgerRecord:
        """Return a stuck operation to `INTENDED` so it can be attempted again.

        This is the only route out of the two states a re-run cannot otherwise clear:
        a `FAILED` record (which short-circuits every replay under the same
        `run_id`) and a torn `IN_PROGRESS` record with no `lro_token` (which no
        resume can re-attach to). Without it the only operator escape is a NEW
        `run_id` — and since the ledger key is `runbook_id|run_id|stage|resource_id`, that
        is a fresh key with NO memory of the in-flight operation, which would let the
        spine re-issue an irreversible mutation blindly. This verb exists to replace
        that unaudited path with a fenced, recorded one; `reason` is the audit trail.

        `COMPLETED` is REFUSED. Re-attempting a finished irreversible operation is
        precisely what this spine exists to prevent.

        Clears `lro_token`: on a torn record there is none, and on a `FAILED` record
        any handle left behind is spent — keeping it would let a later resume
        re-attach to a stale operation instead of re-invoking cleanly.

        Fence rule matches `resume` (>=), NOT `begin`'s exact equality: a torn record
        is by definition owned by an earlier, now-dead lease, so requiring the exact
        token would make the very records this verb exists to clear unclearable. The
        reopening lease takes ownership; a strictly-lower token is still rejected.

        Reopening does NOT by itself make re-invocation safe. It is safe automatically
        only for a provably pre-issuance failure (see `PreIssuanceFailure`); for a torn
        record whose disposition is genuinely unknown, that judgement is the operator's.

        Raises:
            FenceError: If `fencing_token` is stale (strictly lower than the holder's).
            ReplayError: If the record is `INTENDED`/`COMPLETED`, or a concurrent
                modification changed its version.
        """
        record = self._stored_or_record(record)
        if record.state not in (OperationState.IN_PROGRESS, OperationState.FAILED):
            raise ReplayError(
                f"cannot reopen {record.key}: state is {record.state.value} "
                "(only IN_PROGRESS or FAILED may be reopened)"
            )
        if fencing_token < record.fencing_token:
            raise FenceError(
                f"cannot reopen {record.key} with stale token {fencing_token} "
                f"< held {record.fencing_token}"
            )
        reopened = replace(
            record,
            state=OperationState.INTENDED,
            fencing_token=fencing_token,
            lro_token=None,
            post_condition=reason,
            version=record.version + 1,
            updated_at=self._clock.now(),
        )
        if not self._store.update(reopened, expected_version=record.version):
            raise ReplayError(
                f"cannot reopen {record.key}: concurrent modification"
            )
        return reopened

    def resume(
        self,
        runbook_id: str,
        run_id: str,
        stage: Stage,
        resource_id: str,
        *,
        fencing_token: int,
    ) -> LedgerRecord | None:
        """Adopt an IN_PROGRESS record under a valid lease so a crashed worker
        does not deadlock the operation. The resuming token must be >= the
        recorded token: a strictly-greater token is a genuine
        takeover by a newer lease, and an EQUAL token is the current holder
        re-resuming its own record (both are safe; only a strictly-lower,
        already-fenced token is rejected). Returns the rebound record (now owned
        by the resuming lease), or None if there is nothing IN_PROGRESS to
        resume. The caller then re-observes state and drives complete()/fail()."""
        record = self._store.get(ledger_key(runbook_id, run_id, stage, resource_id))
        if record is None or record.state is not OperationState.IN_PROGRESS:
            return None
        if fencing_token < record.fencing_token:
            raise FenceError(
                f"cannot resume {record.key} with stale token {fencing_token} "
                f"< held {record.fencing_token}"
            )
        rebound = replace(
            record,
            fencing_token=fencing_token,
            version=record.version + 1,
            updated_at=self._clock.now(),
        )
        if not self._store.update(rebound, expected_version=record.version):
            raise ReplayError(f"cannot resume {record.key}: concurrent modification")
        return rebound

    def rebind_intent(
        self,
        runbook_id: str,
        run_id: str,
        stage: Stage,
        resource_id: str,
        *,
        fencing_token: int,
    ) -> LedgerRecord | None:
        """Adopt an INTENDED record under a STRICTLY-GREATER fencing token so a genuine
        takeover can then `begin()` it (a crash before `begin()` otherwise leaves the
        record unrecoverable, since `begin` needs exact-token equality and `resume`
        only adopts IN_PROGRESS). An EQUAL token needs no rebind — the current holder
        already owns the record and can `begin()` directly, so this returns None for it
        and the caller proceeds. A strictly-lower token is rejected. Returns the rebound
        record, or None if there is no INTENDED record (or the token is merely equal)."""
        record = self._store.get(ledger_key(runbook_id, run_id, stage, resource_id))
        if record is None or record.state is not OperationState.INTENDED:
            return None
        if fencing_token < record.fencing_token:
            raise FenceError(
                f"cannot rebind {record.key} with stale token {fencing_token} "
                f"< held {record.fencing_token}"
            )
        if fencing_token == record.fencing_token:
            return None  # already owned; no rebind needed
        rebound = replace(
            record,
            fencing_token=fencing_token,
            version=record.version + 1,
            updated_at=self._clock.now(),
        )
        if not self._store.update(rebound, expected_version=record.version):
            raise ReplayError(f"cannot rebind {record.key}: concurrent modification")
        return rebound

    def record_lro_token(
        self, record: LedgerRecord, *, fencing_token: int, lro_token: str
    ) -> LedgerRecord:
        """Persist the in-flight LRO continuation token on an IN_PROGRESS record.

        Fenced + version-CAS, and stays IN_PROGRESS (this is not a lifecycle
        transition; it records the resumable handle so a crashed worker re-attaches
        instead of re-issuing an irreversible operation). Preserves all other fields.
        """
        record = self._stored_or_record(record)
        self._require_fence(record, fencing_token)
        if record.state is not OperationState.IN_PROGRESS:
            raise ReplayError(
                f"cannot record lro token for {record.key}: "
                f"state is {record.state.value}"
            )
        updated = replace(
            record,
            lro_token=lro_token,
            version=record.version + 1,
            updated_at=self._clock.now(),
        )
        if not self._store.update(updated, expected_version=record.version):
            raise ReplayError(
                f"cannot record lro token for {record.key}: "
                "concurrent modification (version mismatch)"
            )
        return updated

    def note_error(
        self, record: LedgerRecord, *, fencing_token: int, error: str
    ) -> LedgerRecord:
        """Record why an `IN_PROGRESS` operation could not be finished.

        Not a lifecycle transition: the record stays `IN_PROGRESS` (its outcome is
        genuinely unknown, so it must not be marked FAILED or re-issued), but the
        reason is now stored on it, so a status reader sees *why* it is stuck
        instead of a bare "in progress". Fenced + version-CAS like every write.

        Raises:
            FenceError: If `fencing_token` does not hold the record.
            ReplayError: If the record is not `IN_PROGRESS`, or a concurrent
                modification changed its version.
        """
        record = self._stored_or_record(record)
        self._require_fence(record, fencing_token)
        if record.state is not OperationState.IN_PROGRESS:
            raise ReplayError(
                f"cannot note an error on {record.key}: state is {record.state.value}"
            )
        updated = replace(
            record,
            last_error=error,
            version=record.version + 1,
            updated_at=self._clock.now(),
        )
        if not self._store.update(updated, expected_version=record.version):
            raise ReplayError(
                f"cannot note an error on {record.key}: concurrent modification"
            )
        return updated

    def lookup(
        self, runbook_id: str, run_id: str, stage: Stage, resource_id: str
    ) -> LedgerRecord | None:
        """Return the stored record for one stage of one run, or None if unrecorded."""
        return self._store.get(ledger_key(runbook_id, run_id, stage, resource_id))

    def stage_state(
        self, runbook_id: str, run_id: str, stage: Stage, resource_id: str
    ) -> OperationState | None:
        """Return the current state of an operation, or None if unrecorded.

        Args:
            runbook_id: The runbook the operation belongs to.
            run_id: Identifier of the overall run.
            stage: The stage of the operation.
            resource_id: The resource the operation targets.

        Returns:
            The recorded `OperationState`, or None if no record exists.
        """
        record = self._store.get(ledger_key(runbook_id, run_id, stage, resource_id))
        return record.state if record else None
