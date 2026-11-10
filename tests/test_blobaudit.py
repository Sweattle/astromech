"""The write-once audit store (`AppendBlobAuditSink`) over an in-memory backend."""

from __future__ import annotations

import pytest

from astromech.audit import AuditEmitter, AuditRecord, AuditWriteError, verify_chain
from astromech.blobaudit import (
    AppendBlobAuditSink,
    AppendPositionConflict,
    audit_blob_name,
)
from astromech.cli import _blob_endpoint_from

from tests.doubles import FakeClock, InMemoryAppendBlobs
from tests.stages import APPLY


def _emit(sink: AppendBlobAuditSink, action: str, *, run_id: str = "run1") -> AuditRecord:
    return AuditEmitter(sink, FakeClock()).emit(
        runbook_id="sample", run_id=run_id, stage=APPLY, action=action,
        request_claims="{}", human_identity="alice", workload_identity="mi",
        approval_ref="CHG-1", fencing_token=2, before_state=None, after_state=None,
        rpo_snapshot=None, artifact_digests=(), native_exit_codes=(), ledger_ref="k",
    )


def _ok(sink: AppendBlobAuditSink, run_id: str = "run1") -> bool:
    return verify_chain(sink.read_run("sample", run_id), runbook_id="sample",
                        run_id=run_id).ok


def test_one_blob_per_run_with_its_own_sequence() -> None:
    blobs = InMemoryAppendBlobs()
    sink = AppendBlobAuditSink(blobs)
    assert [_emit(sink, a).sequence for a in ("begin", "complete")] == [1, 2]
    assert _emit(sink, "begin", run_id="run2").sequence == 1
    assert sorted(blobs.blobs) == ["sample/run1.jsonl", "sample/run2.jsonl"]
    assert _ok(sink) and _ok(sink, "run2")
    (first, second) = sink.read_run("sample", "run1")
    assert first.record.action == "begin" and second.prev_hash == first.record_hash


def test_blob_names_are_encoded_and_cannot_collide() -> None:
    assert audit_blob_name("a/b", "c") == "a%2Fb/c.jsonl"
    assert audit_blob_name("a", "b/c") == "a/b%2Fc.jsonl"
    assert audit_blob_name("a/b", "c") != audit_blob_name("a", "b/c")


def test_refuses_a_container_without_an_immutability_policy() -> None:
    blobs = InMemoryAppendBlobs(immutable=False)
    sink = AppendBlobAuditSink(blobs)
    with pytest.raises(AuditWriteError, match="no immutability policy"):
        _emit(sink, "begin")
    assert blobs.blobs == {}  # nothing written
    trial = AppendBlobAuditSink(blobs, require_immutable=False)
    assert _emit(trial, "begin").sequence == 1


def test_a_later_process_continues_the_trail_without_resetting_it() -> None:
    blobs = InMemoryAppendBlobs()
    _emit(AppendBlobAuditSink(blobs), "begin")
    assert _emit(AppendBlobAuditSink(blobs), "complete").sequence == 2
    assert _ok(AppendBlobAuditSink(blobs))


def test_a_writer_that_loses_the_race_re_reads_and_appends_after() -> None:
    blobs = InMemoryAppendBlobs()
    first, second = AppendBlobAuditSink(blobs), AppendBlobAuditSink(blobs)
    _emit(first, "begin")
    _emit(second, "other-writer")
    assert _emit(first, "complete").sequence == 3  # 412, re-read, append
    assert _ok(first)


def test_gives_up_after_bounded_attempts() -> None:
    class AlwaysMoved(InMemoryAppendBlobs):
        def append(self, blob_name: str, data: bytes, *, expected_size: int) -> None:
            raise AppendPositionConflict("moved")

    with pytest.raises(AuditWriteError, match="after 2 attempts"):
        _emit(AppendBlobAuditSink(AlwaysMoved(), max_attempts=2), "x")
    with pytest.raises(ValueError):
        AppendBlobAuditSink(InMemoryAppendBlobs(), max_attempts=0)


def test_a_garbled_line_is_reported_by_verify_not_raised() -> None:
    blobs = InMemoryAppendBlobs()
    sink = AppendBlobAuditSink(blobs)
    _emit(sink, "begin")
    blobs.blobs["sample/run1.jsonl"].extend(b"not json\n")
    assert not _ok(sink)


def test_missing_run_reads_as_empty() -> None:
    assert AppendBlobAuditSink(InMemoryAppendBlobs()).read_run("sample", "x") == []


def test_blob_endpoint_follows_the_table_endpoint() -> None:
    assert (_blob_endpoint_from("https://acct.table.core.windows.net")
            == "https://acct.blob.core.windows.net")
    assert _blob_endpoint_from("http://127.0.0.1:10002/devstoreaccount1") is None
    assert _blob_endpoint_from(None) is None
