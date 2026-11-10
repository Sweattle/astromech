"""The durable audit store (`AzureTableAuditSink`) and the hash chain."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from azure.core.exceptions import ResourceExistsError

from astromech.audit import (
    GENESIS_HASH,
    AuditEmitter,
    AuditRecord,
    AuditWriteError,
    JsonLinesAuditSink,
    StoredAuditRecord,
    audit_payload,
    chain_hash,
    record_from_payload,
    verify_chain,
)
from astromech.models import Stage
from astromech.tablestore import AzureTableAuditSink

from tests.doubles import FakeClock, InMemoryAuditTable
from tests.stages import APPLY


def _emit(
    emitter: AuditEmitter, action: str, *, run_id: str = "run1",
    stage: Stage | None = APPLY,
) -> AuditRecord:
    return emitter.emit(
        runbook_id="sample", run_id=run_id, stage=stage,
        action=action, request_claims='{"resource_id": "/res/db"}',
        human_identity="alice@example", workload_identity="mi://runner",
        approval_ref="CHG-1", fencing_token=4, before_state="secondary",
        after_state="primary", rpo_snapshot=None, artifact_digests=("sha256:ab",),
        native_exit_codes=(0, 2), ledger_ref="sample|run1|apply|/res/db",
    )


def _trail(table: InMemoryAuditTable, run_id: str = "run1") -> list[StoredAuditRecord]:
    return AzureTableAuditSink(table).read_run("sample", run_id)


def _verify(table: InMemoryAuditTable, run_id: str = "run1") -> list[str]:
    report = verify_chain(_trail(table, run_id), runbook_id="sample", run_id=run_id)
    return [*map(str, report.gaps), *report.problems]


def _row(table: InMemoryAuditTable, sequence: int) -> dict[str, object]:
    return next(v for v in table.rows.values() if v["sequence"] == sequence)


def test_payload_round_trips_every_field(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    emitted = _emit(AuditEmitter(AzureTableAuditSink(table), clock), "begin")
    (stored,) = _trail(table)
    assert stored.record == emitted
    assert stored.record.stage == APPLY  # reversibility and gate kept too
    run_level = record_from_payload(audit_payload(
        _emit(AuditEmitter(AzureTableAuditSink(InMemoryAuditTable()), clock),
              "run-started", stage=None)))
    assert run_level.stage is None


def test_sequences_are_per_run_and_rows_are_only_inserted(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    emitter = AuditEmitter(AzureTableAuditSink(table), clock)
    seqs = [_emit(emitter, a).sequence for a in ("begin", "complete")]
    seqs.append(_emit(emitter, "begin", run_id="run2").sequence)
    assert seqs == [1, 2, 1]
    assert table.inserts == 3
    assert sorted(rk for _pk, rk in table.rows) == ["0000000001", "0000000001", "0000000002"]
    row = _row(table, 2)
    assert row["action"] == "complete" and row["stage"] == "apply"


def test_an_intact_trail_verifies(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    emitter = AuditEmitter(AzureTableAuditSink(table), clock)
    for action in ("run-started", "begin", "complete", "run-finished"):
        _emit(emitter, action)
    report = verify_chain(_trail(table), runbook_id="sample", run_id="run1")
    assert report.ok and report.count == 4
    assert _trail(table)[0].prev_hash == GENESIS_HASH
    assert report.head_hash == _row(table, 4)["hash"]


def test_a_new_process_continues_the_same_chain(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    _emit(AuditEmitter(AzureTableAuditSink(table), clock), "begin")
    # A later pipeline job: fresh sink, same table.
    assert _emit(AuditEmitter(AzureTableAuditSink(table), clock), "complete").sequence == 2
    assert _verify(table) == []


def test_an_edited_record_is_caught(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    emitter = AuditEmitter(AzureTableAuditSink(table), clock)
    for action in ("begin", "approval-recorded", "complete"):
        _emit(emitter, action)
    row = _row(table, 2)
    payload = json.loads(str(row["payload"]))
    payload["human_identity"] = "mallory@example"
    row["payload"] = json.dumps(payload)
    assert _verify(table) == ["record 2 was changed after it was written"]


def test_a_rehashed_edit_still_breaks_the_next_link(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    emitter = AuditEmitter(AzureTableAuditSink(table), clock)
    for action in ("begin", "approval-recorded", "complete"):
        _emit(emitter, action)
    row = _row(table, 2)
    payload = json.loads(str(row["payload"]))
    payload["human_identity"] = "mallory@example"
    row["payload"] = json.dumps(payload)
    row["hash"] = chain_hash(payload, str(row["prev_hash"]))
    assert _verify(table) == ["record 3 does not follow record 2"]


def test_a_removed_record_is_caught(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    emitter = AuditEmitter(AzureTableAuditSink(table), clock)
    for action in ("begin", "approval-recorded", "complete"):
        _emit(emitter, action)
    del table.rows[next(k for k, v in table.rows.items() if v["sequence"] == 2)]
    report = verify_chain(_trail(table), runbook_id="sample", run_id="run1")
    assert report.gaps == (2,) and not report.ok


def test_a_missing_first_record_and_a_foreign_record_are_caught(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    emitter = AuditEmitter(AzureTableAuditSink(table), clock)
    _emit(emitter, "begin")
    _emit(emitter, "complete")
    del table.rows[next(k for k, v in table.rows.items() if v["sequence"] == 1)]
    problems = _verify(table)
    assert any("starts at 2" in p for p in problems)
    rows = _trail(table)
    report = verify_chain(rows, runbook_id="sample", run_id="other")
    assert any("belongs to sample/run1" in p for p in report.problems)


def test_an_unreadable_row_is_reported_not_raised(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    _emit(AuditEmitter(AzureTableAuditSink(table), clock), "begin")
    _row(table, 1)["payload"] = "{not json"
    assert not verify_chain(_trail(table), runbook_id="sample", run_id="run1").ok


def test_a_writer_that_loses_the_race_takes_the_next_sequence(clock: FakeClock) -> None:
    table = InMemoryAuditTable()
    first, second = AzureTableAuditSink(table), AzureTableAuditSink(table)
    _emit(AuditEmitter(first, clock), "begin")          # first caches head = 1
    _emit(AuditEmitter(second, clock), "other-writer")  # second reads 1, writes 2
    # first still thinks 1 is the head: its insert of 2 gets 409, it re-reads and
    # writes 3, linked to the other writer's record.
    assert _emit(AuditEmitter(first, clock), "complete").sequence == 3
    assert _verify(table) == []


def test_gives_up_after_bounded_attempts(clock: FakeClock) -> None:
    class AlwaysTaken(InMemoryAuditTable):
        def create_entity(self, entity: dict[str, object]) -> None:
            raise ResourceExistsError("taken")

    with pytest.raises(AuditWriteError, match="after 3 attempts"):
        _emit(AuditEmitter(AzureTableAuditSink(AlwaysTaken(), max_attempts=3), clock), "x")
    with pytest.raises(ValueError):
        AzureTableAuditSink(InMemoryAuditTable(), max_attempts=0)


def test_empty_trail_reports_nothing(clock: FakeClock) -> None:
    report = verify_chain([], runbook_id="sample", run_id="run1")
    assert report.count == 0 and report.ok and report.head_hash is None


# ---- the local-file option uses the same chain ----------------------------- #


def test_file_sink_chain_verifies_and_shows_edits(tmp_path: Path, clock: FakeClock) -> None:
    path = tmp_path / "audit.jsonl"
    emitter = AuditEmitter(JsonLinesAuditSink(str(path)), clock)
    for action in ("begin", "complete"):
        _emit(emitter, action)
    _emit(AuditEmitter(JsonLinesAuditSink(str(path)), clock), "run-finished")
    sink = JsonLinesAuditSink(str(path))
    assert verify_chain(sink.read_run("sample", "run1"), runbook_id="sample",
                        run_id="run1").ok
    lines = path.read_text().splitlines()
    lines[1] = lines[1].replace("alice@example", "mallory@example")
    path.write_text("\n".join(lines) + "\n")
    report = verify_chain(JsonLinesAuditSink(str(path)).read_run("sample", "run1"),
                          runbook_id="sample", run_id="run1")
    assert report.problems == ("record 2 was changed after it was written",)


def test_file_rows_written_before_chaining_are_flagged(tmp_path: Path, clock: FakeClock) -> None:
    path = tmp_path / "audit.jsonl"
    old = audit_payload(_emit(AuditEmitter(AzureTableAuditSink(InMemoryAuditTable()),
                                           clock), "begin"))
    path.write_text(json.dumps(old) + "\n")
    sink = JsonLinesAuditSink(str(path))
    assert _emit(AuditEmitter(sink, clock), "complete").sequence == 2
    report = verify_chain(sink.read_run("sample", "run1"), runbook_id="sample",
                          run_id="run1")
    assert "record 1 has no hash (written before hash chaining)" in report.problems
