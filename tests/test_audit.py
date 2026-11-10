from __future__ import annotations

from astromech.audit import AuditEmitter, AuditRecord, detect_gaps

from tests.doubles import FakeClock, InMemoryAuditSink
from tests.stages import APPLY


def _emit(emitter: AuditEmitter, action: str, run_id: str = "run1") -> AuditRecord:
    return emitter.emit(
        runbook_id="sample",
        run_id=run_id,
        stage=APPLY,
        action=action,
        request_claims="run_id=run1;stage=apply;target=srv/db",
        human_identity="alice@example",
        workload_identity="mi://assimilate-irreversible",
        approval_ref="approval-service:9f3c",
        fencing_token=1,
        before_state="secondary",
        after_state="primary",
        rpo_snapshot="2026-07-21T12:00:00Z",
        artifact_digests=("sha256:mod",),
        native_exit_codes=(0,),
        ledger_ref="run1|apply|db",
    )


def test_sequence_is_assigned_by_the_sink(clock: FakeClock) -> None:
    sink = InMemoryAuditSink()
    emitter = AuditEmitter(sink, clock)
    r1 = _emit(emitter, "begin")
    r2 = _emit(emitter, "complete")
    # Emitter returns the sink-authoritative sequence; the stored records match.
    assert (r1.sequence, r2.sequence) == (1, 2)
    assert [r.sequence for r in sink.records] == [1, 2]
    assert r1.emitted_at == clock.now()


def test_all_required_fields_are_captured(clock: FakeClock) -> None:
    sink = InMemoryAuditSink()
    rec = _emit(AuditEmitter(sink, clock), "begin")
    assert rec.request_claims.startswith("run_id=run1")
    assert rec.human_identity == "alice@example"
    assert rec.workload_identity == "mi://assimilate-irreversible"
    assert rec.approval_ref == "approval-service:9f3c"
    assert rec.fencing_token == 1
    assert rec.native_exit_codes == (0,)
    assert rec.ledger_ref == "run1|apply|db"
    assert rec.stage is APPLY


def test_each_run_gets_its_own_sequence_starting_at_one(clock: FakeClock) -> None:
    # The sink keys its counter by run_id: a second run must restart at 1,
    # not continue the first run's counter. Guards against a single global seq.
    sink = InMemoryAuditSink()
    emitter = AuditEmitter(sink, clock)
    _emit(emitter, "begin", run_id="run1")
    _emit(emitter, "complete", run_id="run1")
    _emit(emitter, "begin", run_id="run2")
    assert [r.sequence for r in sink.records] == [1, 2, 1]


def test_detect_gaps_finds_missing_sequence() -> None:
    assert detect_gaps([1, 2, 3]) == []
    assert detect_gaps([1, 3]) == [2]
    assert detect_gaps([]) == []
    assert detect_gaps([5]) == []  # single element, no gap
    assert detect_gaps([3, 1]) == [2]  # order-independent
    assert detect_gaps([1, 1, 3]) == [2]  # duplicates collapse


def test_detect_gaps_does_not_mutate_its_input() -> None:
    seqs = [3, 1]
    detect_gaps(seqs)
    assert seqs == [3, 1]
