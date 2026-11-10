"""Approvals: insert-only, checked against the runbook's gates, own table."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from astromech.approvals import Approval, ApprovalLog, Repin
from astromech.models import Reversibility, RunbookDefinition, Stage, UnknownStageError
from astromech.tablestore import AzureTableApprovalStore
from tests.doubles import FakeClock, InMemoryApprovalStore, InMemoryAuditTable

RB = RunbookDefinition("deploy", (
    Stage("prep"),
    Stage("apply", Reversibility.IRREVERSIBLE, gated=True),
))


def test_record_stamps_checks_the_stage_and_the_first_stands() -> None:
    clock = FakeClock()
    log = ApprovalLog(InMemoryApprovalStore(), clock)
    first = log.record(RB, "42", Approval("apply", "alice", "https://ado/approval/1"))
    assert first.created and first.approval.approved_at == clock.now()
    again = log.record(RB, "42", Approval("apply", "mallory"))
    assert not again.created and again.approval == first.approval
    with pytest.raises(ValueError):
        log.record(RB, "42", Approval("prep", "alice"))  # not gated
    with pytest.raises(ValueError):
        log.record(RB, "42", Approval("apply", "  "))  # nobody named
    with pytest.raises(UnknownStageError):
        log.record(RB, "42", Approval("nope", "alice"))
    assert log.find("deploy", "43", "apply") is None


def test_table_store_round_trips_and_never_overwrites() -> None:
    table = InMemoryAuditTable()
    store = AzureTableApprovalStore(table)
    at = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    a = Approval("apply", "alice", "CR-1", at)
    assert store.insert("deploy", "run/odd#id?", a) is True
    assert store.insert("deploy", "run/odd#id?", Approval("apply", "mallory")) is False
    assert store.list("deploy", "run/odd#id?") == [a]
    assert store.list("deploy", "other") == []


def test_a_missing_table_reads_as_no_approvals() -> None:
    from azure.core.exceptions import ResourceNotFoundError

    class Missing(InMemoryAuditTable):
        def query_partition(self, partition_key: str) -> list[dict[str, object]]:
            raise ResourceNotFoundError("TableNotFound")

    assert AzureTableApprovalStore(Missing()).list("deploy", "42") == []


A, B, C = "a" * 64, "b" * 64, "c" * 64


def test_a_repin_is_recorded_once_and_is_not_a_stage_approval() -> None:
    clock = FakeClock()
    log = ApprovalLog(InMemoryApprovalStore(), clock)
    first = log.record_repin("deploy", "42", Repin(A, B, "alice", "hotfix"))
    assert first.created and first.repin.approved_at == clock.now()
    again = log.record_repin("deploy", "42", Repin(A, B, "mallory", "other"))
    assert not again.created and again.repin == first.repin
    assert log.find_repin("deploy", "42", A, B) == first.repin
    assert log.find_repin("deploy", "42", B, A) is None  # one direction only
    assert log.find_repin("deploy", "42", A, C) is None
    assert log.find_repin("deploy", "43", A, B) is None  # one run only
    # It never shows up among the stage approvals, and they never among repins.
    log.record(RB, "42", Approval("apply", "bob"))
    assert set(log.get("deploy", "42")) == {"apply"}
    assert log.repins("deploy", "42") == (first.repin,)
    assert first.repin.key == f"repin|{'a' * 12}|{'b' * 12}"


def test_a_repin_needs_a_name_a_reason_and_a_real_change() -> None:
    log = ApprovalLog(InMemoryApprovalStore(), FakeClock())
    for bad in (Repin(A, B, " ", "why"), Repin(A, B, "alice", ""),
                Repin(A, A, "alice", "why"), Repin("", B, "alice", "why")):
        with pytest.raises(ValueError):
            log.record_repin("deploy", "42", bad)
    assert log.repins("deploy", "42") == ()


def test_repins_round_trip_through_the_table_store() -> None:
    clock = FakeClock()
    log = ApprovalLog(AzureTableApprovalStore(InMemoryAuditTable()), clock)
    first = log.record_repin("deploy", "run/odd#id?", Repin(A, B, "alice", "hotfix"))
    clock.advance(timedelta(minutes=1))
    second = log.record_repin("deploy", "run/odd#id?", Repin(B, C, "bob", "second fix"))
    assert log.repins("deploy", "run/odd#id?") == (first.repin, second.repin)
    assert not log.record_repin(
        "deploy", "run/odd#id?", Repin(A, B, "mallory", "x")).created
