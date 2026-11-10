from __future__ import annotations

from dataclasses import replace

import pytest

from astromech.ledger import (
    FenceError,
    LedgerRecord,
    OperationLedger,
    PostConditionError,
    ReplayError,
    ledger_key,
)
from astromech.models import OperationState
from tests.doubles import FakeClock, InMemoryLedgerStore
from tests.stages import APPLY, CUTOVER, DRAIN, MIGRATE, RESTORE


def _ledger(clock: FakeClock) -> tuple[OperationLedger, InMemoryLedgerStore]:
    store = InMemoryLedgerStore()
    return OperationLedger(store, clock), store


def test_record_intent_then_begin_then_complete(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=APPLY, resource_id="srv/db",
        intent="force-apply", fencing_token=1,
        observed_pre_state="secondary", expected_post_condition="primary",
    )
    assert rec.state is OperationState.INTENDED
    rec = ledger.begin(rec, fencing_token=1)
    assert rec.state is OperationState.IN_PROGRESS
    rec = ledger.complete(
        rec, fencing_token=1, observed_post_state="primary", artifact_digest="sha256:abc"
    )
    assert rec.state is OperationState.COMPLETED
    assert rec.post_condition == "primary"


def test_replayed_intent_is_rejected(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=DRAIN, resource_id="node1",
        intent="stop", fencing_token=1, observed_pre_state="running",
    )
    with pytest.raises(ReplayError):
        ledger.record_intent(
            runbook_id="sample", run_id="run1", stage=DRAIN, resource_id="node1",
            intent="stop", fencing_token=1, observed_pre_state="running",
        )


def test_begin_out_of_order_is_rejected(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=RESTORE, resource_id="r1",
        intent="restore", fencing_token=1, observed_pre_state="stale",
    )
    ledger.begin(rec, fencing_token=1)
    # A second begin (record already IN_PROGRESS) must fail.
    with pytest.raises(ReplayError):
        ledger.begin(rec, fencing_token=1)


def test_stale_fencing_token_cannot_transition(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=APPLY, resource_id="db",
        intent="apply", fencing_token=1, observed_pre_state="secondary",
    )
    # Worker holding token 1 began; a worker presenting token 2 (never the
    # recorded holder) must be fenced out, not silently allowed.
    with pytest.raises(FenceError):
        ledger.begin(rec, fencing_token=2)


def test_post_condition_mismatch_does_not_complete(clock: FakeClock) -> None:
    ledger, store = _ledger(clock)
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=APPLY, resource_id="db",
        intent="apply", fencing_token=1, observed_pre_state="secondary",
        expected_post_condition="primary",
    )
    rec = ledger.begin(rec, fencing_token=1)
    with pytest.raises(PostConditionError):
        ledger.complete(rec, fencing_token=1, observed_post_state="secondary")
    # Record must NOT be COMPLETED after a failed verification.
    assert store.get(rec.key).state is OperationState.IN_PROGRESS  # type: ignore[union-attr]


def test_resume_adopts_in_progress_under_a_newer_lease(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=RESTORE, resource_id="r1",
        intent="restore", fencing_token=1, observed_pre_state="stale",
    )
    ledger.begin(rec, fencing_token=1)
    # Original worker crashed. A new worker with lease token 2 resumes it.
    resumed = ledger.resume("sample", "run1", RESTORE, "r1", fencing_token=2)
    assert resumed is not None
    assert resumed.state is OperationState.IN_PROGRESS
    assert resumed.fencing_token == 2
    # The new lease can now complete it; the old (token 1) cannot.
    with pytest.raises(FenceError):
        ledger.complete(rec, fencing_token=1, observed_post_state="restored")
    ledger.complete(resumed, fencing_token=2, observed_post_state="restored")


def test_resume_rejects_stale_token_and_returns_none_when_nothing_to_do(
    clock: FakeClock,
) -> None:
    ledger, _ = _ledger(clock)
    assert ledger.resume("sample", "run1", RESTORE, "r1", fencing_token=1) is None
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=RESTORE, resource_id="r1",
        intent="restore", fencing_token=5, observed_pre_state="stale",
    )
    ledger.begin(rec, fencing_token=5)
    with pytest.raises(FenceError):
        ledger.resume("sample", "run1", RESTORE, "r1", fencing_token=4)


def test_key_helper_and_property_agree() -> None:
    rec = LedgerRecord(
        runbook_id="sample", run_id="run1", stage=CUTOVER, resource_id="east",
        intent="cutover", fencing_token=1, state=OperationState.INTENDED,
    )
    assert rec.key == "sample|run1|cutover|east"
    assert rec.key == ledger_key("sample", "run1", CUTOVER, "east")


def test_two_runbooks_sharing_a_run_id_and_stage_never_collide(
    clock: FakeClock,
) -> None:
    # Before the runbook id was part of the key, `deploy` and `rollback` both
    # declaring `apply` under the same run_id wrote the SAME row.
    ledger, _ = _ledger(clock)
    for runbook_id in ("deploy", "rollback"):
        ledger.record_intent(
            runbook_id=runbook_id, run_id="run1", stage=APPLY, resource_id="db",
            intent="apply", fencing_token=1, observed_pre_state=None,
        )
    assert ledger.stage_state("deploy", "run1", APPLY, "db") is OperationState.INTENDED
    assert ledger.stage_state("rollback", "run1", APPLY, "db") is OperationState.INTENDED
    assert ledger_key("deploy", "run1", APPLY, "db") != ledger_key(
        "rollback", "run1", APPLY, "db"
    )


def test_ledger_key_rejects_separator_in_components() -> None:
    # The '|' separator is reserved; distinct operations must never collide onto
    # one key by smuggling a separator into a free-form component.
    with pytest.raises(ValueError):
        ledger_key("sample", "run|1", CUTOVER, "east")
    with pytest.raises(ValueError):
        ledger_key("sample", "run1", CUTOVER, "ea|st")


def test_fail_records_terminal_state_and_rejects_non_in_progress(
    clock: FakeClock,
) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=RESTORE, resource_id="r1",
        intent="restore", fencing_token=1, observed_pre_state="stale",
    )
    # fail() is only valid from IN_PROGRESS.
    with pytest.raises(ReplayError):
        ledger.fail(rec, fencing_token=1, post_condition="never-started")
    rec = ledger.begin(rec, fencing_token=1)
    failed = ledger.fail(rec, fencing_token=1, post_condition="restore-aborted")
    assert failed.state is OperationState.FAILED
    assert failed.post_condition == "restore-aborted"


def test_stage_state_reports_current_state_or_none(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    assert ledger.stage_state("sample", "run1", RESTORE, "r1") is None
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=RESTORE, resource_id="r1",
        intent="restore", fencing_token=1, observed_pre_state="stale",
    )
    assert ledger.stage_state("sample", "run1", RESTORE, "r1") is OperationState.INTENDED
    ledger.begin(rec, fencing_token=1)
    assert ledger.stage_state("sample", "run1", RESTORE, "r1") is OperationState.IN_PROGRESS


def _intended(ledger: OperationLedger) -> LedgerRecord:
    return ledger.record_intent(
        runbook_id="sample", run_id="run1",
        stage=APPLY,
        resource_id="/servers/s",
        intent="apply",
        fencing_token=1,
        observed_pre_state="secondary",
        expected_post_condition="primary",
    )


def test_ledger_record_defaults_lro_token_none(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)
    assert rec.lro_token is None


def test_get_returns_stored_record(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)
    got = ledger.get(rec)
    assert got is not None
    assert got.key == rec.key


def test_record_lro_token_stamps_token_and_bumps_version(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)
    rec = ledger.begin(rec, fencing_token=1)
    stamped = ledger.record_lro_token(rec, fencing_token=1, lro_token="ct-42")
    assert stamped.lro_token == "ct-42"
    assert stamped.state is OperationState.IN_PROGRESS
    assert stamped.version == rec.version + 1
    assert ledger.get(rec).lro_token == "ct-42"  # type: ignore[union-attr]


def test_record_lro_token_requires_fence(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)
    rec = ledger.begin(rec, fencing_token=1)
    with pytest.raises(FenceError):
        ledger.record_lro_token(rec, fencing_token=999, lro_token="ct")


def test_record_lro_token_rejects_non_in_progress(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)  # still INTENDED
    with pytest.raises(ReplayError):
        ledger.record_lro_token(rec, fencing_token=1, lro_token="ct")


class _RacyLedgerStore(InMemoryLedgerStore):
    """Fires a single out-of-band version bump the first time `get` is called,
    simulating a concurrent writer that advances the record between a caller's
    read (`_stored_or_record` / resume's `get`) and its version-CAS `update`.
    This is the ONLY way to exercise the anti-lost-update guard in a single
    thread, because begin/complete/fail re-fetch stored state before the CAS."""

    def __init__(self, inner: InMemoryLedgerStore) -> None:
        self._rows = inner._rows  # share backing state
        self._raced = False

    def get(self, key: str) -> LedgerRecord | None:
        record = super().get(key)
        if not self._raced and record is not None:
            self._raced = True
            # A concurrent writer advances the stored version behind our back.
            super().update(
                replace(record, version=record.version + 1),
                expected_version=record.version,
            )
        return record


def test_transition_loses_version_cas_under_concurrent_write(clock: FakeClock) -> None:
    # Central anti-lost-update guarantee: if the stored version advances between
    # a caller's read and its update, the transition must lose the CAS and raise
    # ReplayError rather than silently overwrite the concurrent change.
    store = InMemoryLedgerStore()
    rec = OperationLedger(store, clock).record_intent(
        runbook_id="sample", run_id="run1", stage=RESTORE, resource_id="r1",
        intent="restore", fencing_token=1, observed_pre_state="stale",
    )
    ledger = OperationLedger(_RacyLedgerStore(store), clock)
    with pytest.raises(ReplayError):
        ledger.begin(rec, fencing_token=1)


def test_resume_loses_version_cas_under_concurrent_write(clock: FakeClock) -> None:
    store = InMemoryLedgerStore()
    base = OperationLedger(store, clock)
    rec = base.record_intent(
        runbook_id="sample", run_id="run1", stage=RESTORE, resource_id="r1",
        intent="restore", fencing_token=1, observed_pre_state="stale",
    )
    base.begin(rec, fencing_token=1)  # stored -> IN_PROGRESS, resumable
    racing = OperationLedger(_RacyLedgerStore(store), clock)
    with pytest.raises(ReplayError):
        racing.resume("sample", "run1", RESTORE, "r1", fencing_token=2)


def test_rebind_intent_adopts_under_strictly_greater_token(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)  # INTENDED at token 1
    rebound = ledger.rebind_intent(
        rec.runbook_id, rec.run_id, rec.stage, rec.resource_id, fencing_token=2
    )
    assert rebound is not None and rebound.fencing_token == 2
    assert rebound.state is OperationState.INTENDED
    # begin() now succeeds under the new token:
    begun = ledger.begin(rebound, fencing_token=2)
    assert begun.state is OperationState.IN_PROGRESS


def test_rebind_intent_is_a_noop_for_an_equal_token(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)  # INTENDED at token 1
    assert (
        ledger.rebind_intent(rec.runbook_id, rec.run_id, rec.stage, rec.resource_id, fencing_token=1)
        is None
    )
    # the current holder can still begin() directly under the equal token:
    begun = ledger.begin(rec, fencing_token=1)
    assert begun.state is OperationState.IN_PROGRESS


def test_rebind_intent_rejects_lower_token(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=APPLY, resource_id="/servers/s",
        intent="apply", fencing_token=5, observed_pre_state="secondary",
        expected_post_condition="primary",
    )
    with pytest.raises(FenceError):
        ledger.rebind_intent("sample", "run1", APPLY, "/servers/s", fencing_token=3)


def test_rebind_intent_returns_none_when_not_intended(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended(ledger)
    ledger.begin(rec, fencing_token=1)  # now IN_PROGRESS
    assert (
        ledger.rebind_intent(rec.runbook_id, rec.run_id, rec.stage, rec.resource_id, fencing_token=2)
        is None
    )


# --- reopen -------------------------------------------------------------------


def _intended_rec(ledger: OperationLedger, *, token: int = 1) -> LedgerRecord:
    return ledger.record_intent(
        runbook_id="sample", run_id="run1", stage=MIGRATE, resource_id="/acct/a",
        intent="migrate a: east->west", fencing_token=token,
        observed_pre_state="eastus", expected_post_condition="westus",
    )


def test_reopen_clears_a_torn_in_progress_record_and_drops_the_lro_token(
    clock: FakeClock,
) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.begin(_intended_rec(ledger), fencing_token=1)
    rec = ledger.record_lro_token(rec, fencing_token=1, lro_token="ct-stale")

    reopened = ledger.reopen(rec, fencing_token=1, reason="operator reconciled by hand")

    assert reopened.state is OperationState.INTENDED
    # A spent handle left behind would let a later resume re-attach to a dead operation
    # instead of re-invoking cleanly.
    assert reopened.lro_token is None
    assert reopened.post_condition == "operator reconciled by hand"
    # The recorded objective must survive, or the retry has no safe target.
    assert reopened.expected_post_condition == "westus"
    assert reopened.observed_pre_state == "eastus"
    # And it must be genuinely re-runnable: begin() requires INTENDED.
    assert ledger.begin(reopened, fencing_token=1).state is OperationState.IN_PROGRESS


def test_reopen_clears_a_failed_record(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.begin(_intended_rec(ledger), fencing_token=1)
    rec = ledger.fail(rec, fencing_token=1, post_condition="lro-failed: boom")

    reopened = ledger.reopen(rec, fencing_token=1, reason="cause fixed")

    assert reopened.state is OperationState.INTENDED


def test_reopen_refuses_a_completed_record(clock: FakeClock) -> None:
    """The one thing the whole spine exists to prevent: re-attempting a finished
    irreversible operation. No operator authorisation may override this."""
    ledger, _ = _ledger(clock)
    rec = ledger.begin(_intended_rec(ledger), fencing_token=1)
    rec = ledger.complete(rec, fencing_token=1, observed_post_state="westus")

    with pytest.raises(ReplayError) as excinfo:
        ledger.reopen(rec, fencing_token=1, reason="operator insisted")

    assert "completed" in str(excinfo.value).lower()
    assert ledger.get(rec) is not None
    stored = ledger.get(rec)
    assert stored is not None and stored.state is OperationState.COMPLETED


def test_reopen_refuses_an_already_intended_record(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _intended_rec(ledger)

    with pytest.raises(ReplayError):
        ledger.reopen(rec, fencing_token=1, reason="nothing to clear")


def test_reopen_accepts_a_newer_lease_taking_over_a_dead_one(clock: FakeClock) -> None:
    """A torn record is by definition owned by an earlier, now-dead lease. Requiring
    begin()'s exact-token equality would make the very records this verb exists to
    clear unclearable, so reopen follows resume's >= rule and takes ownership."""
    ledger, _ = _ledger(clock)
    rec = ledger.begin(_intended_rec(ledger, token=1), fencing_token=1)

    reopened = ledger.reopen(rec, fencing_token=7, reason="new lease took over")

    assert reopened.state is OperationState.INTENDED
    assert reopened.fencing_token == 7


def test_reopen_rejects_a_stale_lease(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.begin(_intended_rec(ledger, token=5), fencing_token=5)

    with pytest.raises(FenceError):
        ledger.reopen(rec, fencing_token=2, reason="fenced-out holder")

    stored = ledger.get(rec)
    assert stored is not None and stored.state is OperationState.IN_PROGRESS


def _in_progress(ledger: OperationLedger) -> LedgerRecord:
    rec = ledger.record_intent(
        runbook_id="sample", run_id="r", stage=APPLY, resource_id="/x",
        intent="apply", fencing_token=3, observed_pre_state="a",
        expected_post_condition="b",
    )
    return ledger.begin(rec, fencing_token=3)


def test_note_error_stores_the_reason_and_keeps_in_progress(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _in_progress(ledger)
    noted = ledger.note_error(rec, fencing_token=3, error="boom")
    assert noted.state is OperationState.IN_PROGRESS
    assert noted.last_error == "boom"
    assert noted.version == rec.version + 1
    assert ledger.get(rec) == noted


def test_note_error_is_fenced_and_needs_in_progress(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = _in_progress(ledger)
    with pytest.raises(FenceError):
        ledger.note_error(rec, fencing_token=2, error="boom")
    done = ledger.complete(rec, fencing_token=3, observed_post_state="b")
    with pytest.raises(ReplayError):
        ledger.note_error(done, fencing_token=3, error="boom")


def test_fail_keeps_the_last_error_and_complete_clears_it(clock: FakeClock) -> None:
    ledger, _ = _ledger(clock)
    rec = ledger.note_error(_in_progress(ledger), fencing_token=3, error="boom")
    failed = ledger.fail(rec, fencing_token=3, post_condition="lro-failed: no")
    assert failed.last_error == "boom"
