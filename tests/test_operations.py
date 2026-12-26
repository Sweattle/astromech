from __future__ import annotations

import pytest

from astromech.ledger import LedgerRecord, OperationLedger, ReplayError
from astromech.models import OperationState, Stage
from astromech.operations import (
    LongRunningOperation,
    PollerFactory,
    PreIssuanceFailure,
    run_operation,
)
from tests.doubles import FakeClock, FakeLRO, FakePollerFactory, InMemoryLedgerStore
from tests.stages import APPLY, PREP


def _ledger() -> OperationLedger:
    return OperationLedger(InMemoryLedgerStore(), FakeClock())


def _intended(ledger: OperationLedger, *, expected: str | None = "primary") -> LedgerRecord:
    return ledger.record_intent(
        runbook_id="sample", run_id="run1",
        stage=APPLY,
        resource_id="/servers/s",
        intent="apply",
        fencing_token=1,
        observed_pre_state="secondary",
        expected_post_condition=expected,
    )


def test_fakes_satisfy_the_seam() -> None:
    lro: LongRunningOperation = FakeLRO(token="ct-1")
    assert lro.continuation_token() == "ct-1"
    assert lro.done() is True
    assert lro.status() == "Succeeded"

    fake_factory = FakePollerFactory()
    factory: PollerFactory = fake_factory  # structural check
    resumed = factory.resume("ct-9")
    assert resumed.continuation_token() == "ct-9"
    assert fake_factory.resumed_with == "ct-9"


def test_reconcile_short_circuit_does_not_invoke() -> None:
    # Already at desired state -> complete WITHOUT calling begin().
    ledger = _ledger()
    rec = _intended(ledger)
    calls = {"begin": 0}

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "primary",
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.COMPLETED
    assert calls["begin"] == 0


def test_fresh_op_invokes_once_persists_token_and_completes() -> None:
    ledger = _ledger()
    rec = _intended(ledger)
    poller = FakeLRO(token="ct-100")
    calls = {"begin": 0}
    seq = iter(["secondary", "primary"])  # pre-state (not desired), then post-state (desired)

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return poller

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: next(seq),
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert calls["begin"] == 1
    assert out.state is OperationState.COMPLETED
    assert poller.result_calls == 1
    stored = ledger.get(rec)
    assert stored is not None
    assert stored.lro_token == "ct-100"


def test_post_condition_mismatch_records_failed() -> None:
    ledger = _ledger()
    rec = _intended(ledger, expected="primary")
    # observe(): pre-state (not desired) -> invoke; then a WRONG post-state.
    seq = iter(["secondary", "wrong-state"])
    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: next(seq),
        begin=lambda: FakeLRO(token="ct-x"),
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.FAILED
    assert "post-condition" in (out.post_condition or "")


def test_poller_failure_records_failed() -> None:
    ledger = _ledger()
    rec = _intended(ledger)
    failing = FakeLRO(token="ct-err", status="Failed", terminal_failure=True)

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",  # never reaches desired
        begin=lambda: failing,
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.FAILED
    assert "lro-failed" in (out.post_condition or "")


def _in_progress(
    ledger: OperationLedger,
    *,
    stage: Stage = APPLY,
    lro_token: str | None = None,
    expected: str | None = "primary",
) -> LedgerRecord:
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1",
        stage=stage,
        resource_id="/r",
        intent="op",
        fencing_token=1,
        observed_pre_state="secondary",
        expected_post_condition=expected,
    )
    rec = ledger.begin(rec, fencing_token=1)
    if lro_token is not None:
        rec = ledger.record_lro_token(rec, fencing_token=1, lro_token=lro_token)
    return rec


def test_in_progress_with_token_resumes_and_never_calls_begin() -> None:
    ledger = _ledger()
    rec = _in_progress(ledger, lro_token="ct-resume")
    factory = FakePollerFactory(FakeLRO(token="ct-resume"))
    calls = {"begin": 0}
    # World not yet at the objective when reconcile checks (so the token IS resumed), then
    # reaches it for the post-resume observe.
    seq = iter(["secondary", "primary"])

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: next(seq),
        begin=begin,
        poller_factory=factory,
    )
    assert factory.resumed_with == "ct-resume"
    assert calls["begin"] == 0
    assert out.state is OperationState.COMPLETED


def test_intended_higher_fence_takeover_adopts_then_begins_and_completes() -> None:
    # Crash after record_intent (INTENDED at token 1) but BEFORE begin(): a higher-fence
    # worker (token 2) must ADOPT the stranded INTENDED record via rebind_intent so
    # begin()'s exact-token check passes, then invoke and complete. Without
    # the adoption, begin(token=2) would FenceError against the record's token 1.
    ledger = _ledger()
    rec = _intended(ledger, expected="primary")  # INTENDED at token 1, never began
    calls = {"begin": 0}
    seq = iter(["secondary", "primary"])  # pre-state (not desired), then post-state

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO(token="ct-new")

    out = run_operation(
        ledger, rec,
        fencing_token=2,              # strictly-greater lease takes over
        desired_state="primary",
        observe=lambda: next(seq),
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert calls["begin"] == 1
    assert out.state is OperationState.COMPLETED
    assert out.fencing_token == 2     # record adopted under the new lease


def test_in_progress_reconciles_to_persisted_target_without_new_begin() -> None:
    # A resumed IN_PROGRESS op reconciles toward its PERSISTED objective and IGNORES a
    # freshly-derived desired_state; it re-attaches to the token, never re-issuing begin.
    ledger = _ledger()
    rec = _in_progress(ledger, lro_token="ct-resume", expected="primary")
    factory = FakePollerFactory(FakeLRO(token="ct-resume"))
    calls = {"begin": 0}

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="secondary",    # fresh desired DIFFERS from persisted "primary"
        observe=lambda: "primary",    # live state == persisted objective
        begin=begin,
        poller_factory=factory,
    )
    assert calls["begin"] == 0
    assert factory.resumed_with == "ct-resume"
    assert out.state is OperationState.COMPLETED  # reconciled to persisted, not fresh


def test_in_progress_reconciles_before_resuming_when_world_already_at_desired() -> None:
    # Reconcile-first (Commission #2): a resumed IN_PROGRESS op observes the live world
    # BEFORE re-attaching to its persisted LRO token. If the world already reached the
    # objective, complete WITHOUT the token -- a completed irreversible op must be
    # reportable even when the persisted LRO handle is stale/unreadable (here resuming the
    # poller would raise).
    ledger = _ledger()
    rec = _in_progress(ledger, lro_token="ct-resume", expected="primary")
    factory = FakePollerFactory(FakeLRO(token="ct-resume", fail=True))  # resume would blow up

    def _forbidden_begin() -> FakeLRO:
        raise AssertionError("begin() must not be called on a reconcile short-circuit")

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "primary",  # world already at the objective
        begin=_forbidden_begin,
        poller_factory=factory,
    )
    assert out.state is OperationState.COMPLETED
    assert factory.resumed_with is None  # never needed the token


def test_torn_irreversible_without_token_reconciles_not_reinvokes() -> None:
    ledger = _ledger()
    rec = _in_progress(ledger, stage=APPLY, lro_token=None)
    calls = {"begin": 0}

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "primary",  # already at desired
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert calls["begin"] == 0
    assert out.state is OperationState.COMPLETED


def test_torn_irreversible_without_token_stays_in_progress_when_not_at_desired() -> None:
    # a torn IN_PROGRESS irreversible record with no persisted token whose
    # world is NOT yet at desired must stay IN_PROGRESS (-> INDETERMINATE upstream), NOT
    # be marked FAILED — the LRO may still be running — and must NEVER be re-invoked.
    ledger = _ledger()
    rec = _in_progress(ledger, stage=APPLY, lro_token=None)

    def _forbidden_begin() -> FakeLRO:
        raise AssertionError("begin() must not be called for a torn irreversible record")

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",  # not reconciled
        begin=_forbidden_begin,
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.IN_PROGRESS  # NOT FAILED, NOT re-invoked


def test_torn_reversible_without_token_retries_invoke() -> None:
    ledger = _ledger()
    rec = _in_progress(ledger, stage=PREP, lro_token=None, expected="ready")
    calls = {"begin": 0}

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO(token="ct-retry")

    # first observe (pre-state) not-ready; after invoke, observe reports ready.
    seq = iter(["not-ready", "ready"])

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="ready",
        observe=lambda: next(seq),
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert calls["begin"] == 1
    assert out.state is OperationState.COMPLETED


def test_reconcile_short_circuit_with_mismatched_expected_records_failed() -> None:
    ledger = _ledger()
    rec = _intended(ledger, expected="primary")  # recorded expected post-condition
    calls = {"begin": 0}

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="mismatch",   # caller desired != recorded expected
        observe=lambda: "mismatch",  # already at caller-desired -> short-circuit
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert calls["begin"] == 0
    assert out.state is OperationState.FAILED
    assert "post-condition" in (out.post_condition or "")


def test_completed_record_is_returned_unchanged() -> None:
    ledger = _ledger()
    rec = _intended(ledger)
    rec = ledger.begin(rec, fencing_token=1)
    done = ledger.complete(rec, fencing_token=1, observed_post_state="primary")
    calls = {"begin": 0}

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, done,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "primary",
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.COMPLETED
    assert calls["begin"] == 0


def test_higher_fence_takeover_resumes_crashed_worker_to_completed() -> None:
    # Worker 1 begins an irreversible op and persists an lro_token, then crashes.
    # Worker 2 (fencing_token=2, higher lease) must drive it to COMPLETED without
    # a FenceError and without calling begin again.
    ledger = _ledger()
    rec = _in_progress(ledger, lro_token="ct-crash")

    factory = FakePollerFactory(FakeLRO(token="ct-crash"))
    calls = {"begin": 0}
    # Worker 2 observes the world NOT yet at desired (so it resumes worker 1's token),
    # which then reaches the objective for the post-resume observe.
    seq = iter(["secondary", "primary"])

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, rec,
        fencing_token=2,
        desired_state="primary",
        observe=lambda: next(seq),
        begin=begin,
        poller_factory=factory,
    )
    assert calls["begin"] == 0
    assert out.state is OperationState.COMPLETED
    assert factory.resumed_with == "ct-crash"


def test_irreversible_pre_invoke_guard_fails_before_begin_on_desired_mismatch() -> None:
    # An irreversible stage with expected_post_condition="primary" must NOT call
    # begin() when desired_state="secondary" — fail CLOSED before mutating.
    ledger = _ledger()
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1",
        stage=APPLY,
        resource_id="/servers/guard",
        intent="apply",
        fencing_token=1,
        observed_pre_state="primary",
        expected_post_condition="primary",
    )
    calls = {"begin": 0}

    def begin() -> FakeLRO:
        calls["begin"] += 1
        return FakeLRO()

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="secondary",   # mismatches expected_post_condition="primary"
        observe=lambda: "primary",   # != desired "secondary" -> no short-circuit
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    assert calls["begin"] == 0
    assert out.state is OperationState.FAILED
    assert out.post_condition is not None


def test_finalize_provider_terminal_failure_marks_failed() -> None:
    # ProviderTerminalFailure is the ONLY post-issuance signal → FAILED.
    ledger = _ledger()
    rec = _intended(ledger)

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",  # not desired -> begin fires
        begin=lambda: FakeLRO(terminal_failure=True),
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.FAILED
    assert "lro-failed" in (out.post_condition or "")


def test_finalize_poller_timeout_leaves_in_progress_with_token() -> None:
    # A local poller timeout must NOT mark FAILED; record stays IN_PROGRESS with
    # the token already persisted so a resume can re-attach.
    ledger = _ledger()
    rec = _intended(ledger)

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",  # not desired -> begin fires
        begin=lambda: FakeLRO(token="ct-1", timeout=True),
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.IN_PROGRESS
    assert out.lro_token == "ct-1"


def test_finalize_uncategorised_exception_leaves_in_progress() -> None:
    # An unclassified post-issuance exception (RuntimeError) must NOT mark FAILED;
    # record stays IN_PROGRESS (resumable / INDETERMINATE upstream).
    ledger = _ledger()
    rec = _intended(ledger)

    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",  # not desired -> begin fires
        begin=lambda: FakeLRO(fail=True),
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.IN_PROGRESS
    assert out.lro_token == "ct-1"  # token preserved so a resume can re-attach


class _RaceOnceLedger(OperationLedger):
    """Raises `ReplayError` the FIRST time `begin()` is called — simulating a lost CAS
    race in which a concurrent caller already advanced the record to IN_PROGRESS + a
    persisted LRO token. On the reload the loser must land in the IN_PROGRESS branch
    (resume the winner's op) rather than re-issuing its own `begin()`."""

    def __init__(self, store: InMemoryLedgerStore, clock: FakeClock, *, lro_token: str) -> None:
        super().__init__(store, clock)
        self._raised = False
        self._lro_token = lro_token

    def begin(self, record: LedgerRecord, *, fencing_token: int) -> LedgerRecord:
        if not self._raised:
            self._raised = True
            # The "winner" advances the shared record, then THIS caller's CAS loses.
            won = super().begin(record, fencing_token=fencing_token)
            super().record_lro_token(won, fencing_token=fencing_token, lro_token=self._lro_token)
            raise ReplayError("lost begin race")
        return super().begin(record, fencing_token=fencing_token)


def test_run_operation_reloads_and_resumes_after_losing_begin_race() -> None:
    # a lost begin() CAS race must not escape as ReplayError nor re-issue the
    # operation. run_operation reloads, finds the record already IN_PROGRESS with a
    # persisted token, and resumes it — the loser never calls its own begin().
    ledger = _RaceOnceLedger(InMemoryLedgerStore(), FakeClock(), lro_token="ct-1")
    rec = _intended(ledger, expected="b")
    begins = 0

    def begin() -> FakeLRO:
        nonlocal begins
        begins += 1
        return FakeLRO(token="ct-1")

    final = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="b",
        observe=lambda: "b",
        begin=begin,
        poller_factory=FakePollerFactory(FakeLRO(token="ct-1")),
    )
    assert final.state is OperationState.COMPLETED
    assert begins == 0  # loser resumed the winner's op; never issued its own begin()



# --- a pre-issuance failure must not strand the record ------------------------


def test_pre_issuance_failure_returns_the_record_to_intended_not_torn() -> None:
    """The poisoning path. begin() is reached only AFTER the ledger has moved the
    record to IN_PROGRESS, so a throw there used to leave it IN_PROGRESS with no LRO
    token -- a state no resume can re-attach to and no replay can clear, for the life
    of the run_id. Provably-unissued failures now return the record to INTENDED."""
    ledger = _ledger()
    rec = _intended(ledger)

    def begin() -> FakeLRO:
        raise PreIssuanceFailure("429 TooManyRequests")

    with pytest.raises(PreIssuanceFailure):
        run_operation(
            ledger, rec,
            fencing_token=1,
            desired_state="primary",
            observe=lambda: "secondary",
            begin=begin,
            poller_factory=FakePollerFactory(),
        )

    stored = ledger.get(rec)
    assert stored is not None
    assert stored.state is OperationState.INTENDED
    assert stored.lro_token is None
    # The objective must survive, or the retry has no safe target to reconcile toward.
    assert stored.expected_post_condition == "primary"
    assert stored.post_condition is not None
    assert "not issued" in stored.post_condition


def test_account_is_reattemptable_after_a_pre_issuance_failure() -> None:
    """A 429 must not poison the resource under the same run_id. A pipeline retry
    reuses its run_id, so the record must stay re-attemptable."""
    ledger = _ledger()
    rec = _intended(ledger)
    poller = FakeLRO(token="ct-retry")
    attempts = {"n": 0}

    def begin() -> FakeLRO:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PreIssuanceFailure("429 TooManyRequests")
        return poller

    with pytest.raises(PreIssuanceFailure):
        run_operation(
            ledger, rec,
            fencing_token=1,
            desired_state="primary",
            observe=lambda: "secondary",
            begin=begin,
            poller_factory=FakePollerFactory(),
        )

    # Same run_id, same lease: the retry proceeds instead of returning INDETERMINATE.
    seq = iter(["secondary", "primary"])
    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: next(seq),
        begin=begin,
        poller_factory=FakePollerFactory(),
    )

    assert out.state is OperationState.COMPLETED
    assert attempts["n"] == 2
    assert out.lro_token == "ct-retry"


def test_an_unclassified_begin_failure_is_still_left_torn_for_an_operator() -> None:
    """The safety half of the reopen rule. Only a PROVABLY pre-issuance failure is auto-cleared; an
    ambiguous throw (a socket timeout Azure may have accepted) must keep the record
    IN_PROGRESS so nothing re-issues an irreversible mutation behind the operator."""
    ledger = _ledger()
    rec = _intended(ledger)

    def begin() -> FakeLRO:
        raise TimeoutError("connection reset; disposition unknown")

    with pytest.raises(TimeoutError):
        run_operation(
            ledger, rec,
            fencing_token=1,
            desired_state="primary",
            observe=lambda: "secondary",
            begin=begin,
            poller_factory=FakePollerFactory(),
        )

    stored = ledger.get(rec)
    assert stored is not None
    assert stored.state is OperationState.IN_PROGRESS
    assert stored.lro_token is None


# --- unverifiable operations (desired_state=None) --------------------------------
# Some provider actions leave no observable that distinguishes "done" from "not done"
# (e.g. a force action already at its end state). They still get the full ledger -- recorded intent, persisted
# token, at-most-once issuance -- but no reconcile and no post-condition.


def test_unverifiable_op_invokes_even_when_the_world_looks_desired() -> None:
    # With no desired_state there is nothing to reconcile TOWARD, so the reconcile
    # short-circuit must not fire: a verifiable op observing "primary" would complete
    # without invoking, and silently skipping a forced online is exactly the failure mode
    # the unverified mode exists to avoid.
    ledger = _ledger()
    rec = _intended(ledger, expected=None)
    calls: list[str] = []

    def begin() -> LongRunningOperation:
        calls.append("begin")
        return FakeLRO(token="ct-u")

    final = run_operation(
        ledger,
        rec,
        fencing_token=1,
        desired_state=None,
        observe=lambda: "primary",
        begin=begin,
        poller_factory=FakePollerFactory(),
    )

    assert calls == ["begin"]
    assert final.state is OperationState.COMPLETED


def test_unverifiable_op_completes_on_the_lro_verdict_without_asserting_a_post_state() -> None:
    # The observed post-state is recorded for the audit trail but never asserted on --
    # there is no recorded objective to assert it against.
    ledger = _ledger()
    rec = _intended(ledger, expected=None)

    final = run_operation(
        ledger,
        rec,
        fencing_token=1,
        desired_state=None,
        observe=lambda: "anything-at-all",
        begin=lambda: FakeLRO(token="ct-u"),
        poller_factory=FakePollerFactory(),
    )

    assert final.state is OperationState.COMPLETED
    assert final.post_condition == "anything-at-all"


def test_unverifiable_op_records_its_lro_token_for_a_resume() -> None:
    ledger = _ledger()
    rec = _intended(ledger, expected=None)
    tokens: list[str | None] = []

    def begin() -> LongRunningOperation:
        return FakeLRO(token="ct-forced", status="InProgress")

    run_operation(
        ledger,
        rec,
        fencing_token=1,
        desired_state=None,
        observe=lambda: "x",
        begin=begin,
        poller_factory=FakePollerFactory(),
    )
    stored = ledger.get(rec)
    assert stored is not None
    tokens.append(stored.lro_token)
    assert tokens == ["ct-forced"]


def test_unverifiable_resume_reattaches_to_the_token_and_never_reinvokes() -> None:
    # H4's core guarantee for the forced path: a crash mid-op is resumed through the
    # persisted token, not by firing an irreversible mutation a second time.
    ledger = _ledger()
    rec = _in_progress(ledger, lro_token="ct-forced", expected=None)
    factory = FakePollerFactory()

    def begin() -> LongRunningOperation:
        raise AssertionError("begin must never be called on a resume")

    final = run_operation(
        ledger,
        rec,
        fencing_token=1,
        desired_state=None,
        observe=lambda: "secondary",
        begin=begin,
        poller_factory=factory,
    )

    assert factory.resumed_with == "ct-forced"
    assert final.state is OperationState.COMPLETED


def test_unverifiable_desired_against_a_recorded_objective_fails_closed() -> None:
    # The caller contract: an unverifiable run must pair with an intent that recorded NO
    # objective. Pairing desired_state=None with a record that HAS one is a caller bug
    # (two different operations aliased onto one key) and the pre-invoke guard catches it
    # before anything irreversible is issued.
    ledger = _ledger()
    rec = _intended(ledger, expected="primary")

    def begin() -> LongRunningOperation:
        raise AssertionError("the guard must fire before begin")

    final = run_operation(
        ledger,
        rec,
        fencing_token=1,
        desired_state=None,
        observe=lambda: "secondary",
        begin=begin,
        poller_factory=FakePollerFactory(),
    )

    assert final.state is OperationState.FAILED
    assert "pre-invoke-guard" in (final.post_condition or "")


def test_verifiable_irreversible_op_without_a_recorded_objective_fails_closed() -> None:
    # The mirror of the guard above. desired_state is not None declares the operation
    # VERIFIABLE, so the record must carry the objective that completion is checked
    # against. A torn or legacy row deserialises a missing property to None
    # (`tablestore._opt_str`), and completing on None skips post-condition verification
    # altogether -- so issue nothing and fail closed instead.
    ledger = _ledger()
    rec = _intended(ledger, expected=None)

    def begin() -> LongRunningOperation:
        raise AssertionError("the guard must fire before begin")

    final = run_operation(
        ledger,
        rec,
        fencing_token=1,
        desired_state="secondary",
        observe=lambda: "primary",  # != desired -> no reconcile short-circuit
        begin=begin,
        poller_factory=FakePollerFactory(),
    )

    assert final.state is OperationState.FAILED
    assert "pre-invoke-guard" in (final.post_condition or "")
    assert "expected_post_condition" in (final.post_condition or "")


def test_a_record_without_an_objective_already_at_desired_still_reconciles() -> None:
    # The guard sits AFTER the reconcile check deliberately: when the resource already
    # holds the desired state nothing needs issuing, so a record missing its objective
    # is completed rather than failed. Only a run that would actually MUTATE fails.
    ledger = _ledger()
    rec = _intended(ledger, expected=None)

    def begin() -> LongRunningOperation:
        raise AssertionError("nothing should be issued when already reconciled")

    final = run_operation(
        ledger,
        rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "primary",
        begin=begin,
        poller_factory=FakePollerFactory(),
    )

    assert final.state is OperationState.COMPLETED


# --- errors are recorded, never swallowed ---------------------------------------


def test_poller_timeout_records_why_it_is_still_in_progress() -> None:
    ledger = _ledger()
    rec = _intended(ledger)
    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",
        begin=lambda: FakeLRO(token="ct-1", timeout=True),
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.IN_PROGRESS
    assert out.last_error is not None and "timed out" in out.last_error
    stored = ledger.get(rec)
    assert stored is not None and stored.last_error == out.last_error


def test_uncategorised_poller_error_is_recorded_on_the_record() -> None:
    ledger = _ledger()
    rec = _intended(ledger)
    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",
        begin=lambda: FakeLRO(status="socket reset", fail=True),
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.IN_PROGRESS
    assert out.last_error is not None
    assert "RuntimeError: socket reset" in out.last_error
    assert "outcome unknown" in out.last_error


def test_unclassified_begin_failure_is_recorded_before_it_propagates() -> None:
    ledger = _ledger()
    rec = _intended(ledger)

    def begin() -> FakeLRO:
        raise TimeoutError("connection reset")

    with pytest.raises(TimeoutError):
        run_operation(
            ledger, rec,
            fencing_token=1,
            desired_state="primary",
            observe=lambda: "secondary",
            begin=begin,
            poller_factory=FakePollerFactory(),
        )
    stored = ledger.get(rec)
    assert stored is not None and stored.state is OperationState.IN_PROGRESS
    assert stored.last_error is not None
    assert "TimeoutError: connection reset" in stored.last_error


def test_torn_irreversible_record_without_a_reason_gets_one() -> None:
    ledger = _ledger()
    rec = ledger.begin(_intended(ledger), fencing_token=1)  # torn: no token, no error
    out = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",
        begin=lambda: pytest.fail("must not re-issue"),
        poller_factory=FakePollerFactory(),
    )
    assert out.state is OperationState.IN_PROGRESS
    assert out.last_error is not None and "no handle" in out.last_error


def test_completing_after_an_error_clears_it() -> None:
    ledger = _ledger()
    rec = _intended(ledger)
    first = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "secondary",
        begin=lambda: FakeLRO(token="ct-1", timeout=True),
        poller_factory=FakePollerFactory(),
    )
    assert first.last_error is not None
    done = run_operation(
        ledger, rec,
        fencing_token=1,
        desired_state="primary",
        observe=lambda: "primary",
        begin=lambda: pytest.fail("must not re-issue"),
        poller_factory=FakePollerFactory(),
    )
    assert done.state is OperationState.COMPLETED
    assert done.last_error is None


# --------------------------------------------------------------------------- #
# Reading Azure's answer about a saved operation URL
# --------------------------------------------------------------------------- #

import pytest as _pytest  # noqa: E402

from astromech.operations import (  # noqa: E402
    ARM_OPERATION,
    Progress,
    _silence_is_believed,
    arm_operation_status,
    saved_operation_url,
)


@_pytest.mark.parametrize("code,body,progress", [
    # Azure-AsyncOperation style: HTTP 200 and a status in the body.
    (200, '{"status": "Succeeded"}', Progress.SUCCEEDED),
    (200, '{"status": "InProgress"}', Progress.RUNNING),
    (200, '{"status": "Updating"}', Progress.RUNNING),
    (200, '{"Status": "succeeded"}', Progress.SUCCEEDED),  # any case
    (200, '{"status": "Failed", "error": {"code": "Conflict", "message": "no"}}',
     Progress.FAILED),
    (200, '{"status": "Canceled"}', Progress.FAILED),
    # Location style: 202 while working, then 200 or 204 with no status.
    (202, "", Progress.RUNNING),
    (204, None, Progress.SUCCEEDED),
    (200, "", Progress.SUCCEEDED),
    (200, '{"id": "/subscriptions/0/x", "properties": {}}', Progress.SUCCEEDED),
    # Not an answer: never guessed at.
    (404, "", Progress.GONE),
    (410, "", Progress.GONE),
    (401, "", Progress.UNKNOWN),
    (429, "", Progress.UNKNOWN),
    (500, "oops", Progress.UNKNOWN),
    (200, "<html>", Progress.UNKNOWN),
])
def test_arm_operation_status_reads_both_styles_of_answer(
    code: int, body: str | None, progress: Progress,
) -> None:
    assert arm_operation_status(code, body).progress is progress


@pytest.mark.parametrize("url, idle, url_ran, busy_ran, believed_after", [
    # The URL could not be asked. "Idle" does not outweigh it.
    (Progress.UNKNOWN, False, False, False, 3),
    (Progress.UNKNOWN, True, False, False, 3),
    (Progress.UNKNOWN, True, False, True, 3),
    (Progress.UNKNOWN, False, False, True, None),
    (Progress.UNKNOWN, True, True, False, None),
    (Progress.UNKNOWN, False, True, False, None),
    # Azure has no record of it.
    (Progress.GONE, True, True, True, 1),
    (Progress.GONE, False, True, False, 3),
    (Progress.GONE, False, False, True, None),
    # There is no URL.
    (None, True, False, True, 1),
    (None, False, False, False, 1),
    (None, False, False, True, None),
])
def test_when_silence_is_believed(
    url: Progress | None, idle: bool, url_ran: bool, busy_ran: bool,
    believed_after: int | None,
) -> None:
    first = next((looks for looks in range(1, 50) if _silence_is_believed(
        url, looks=looks, idle=idle, url_said_running=url_ran,
        busy_said_running=busy_ran)), None)
    assert first == believed_after


def test_a_failed_operation_carries_azures_reason() -> None:
    status = arm_operation_status(
        200, '{"status": "Failed", "error": {"code": "Conflict", "message": "region offline"}}')
    assert status.detail == "Failed: Conflict: region offline"


def test_saved_operation_url_only_reads_its_own_prefix() -> None:
    assert saved_operation_url(ARM_OPERATION + "https://x/y") == "https://x/y"
    assert saved_operation_url("ct-42") is None           # an SDK poller token
    assert saved_operation_url("astromech:sync-done:go") is None
    assert saved_operation_url(None) is None
