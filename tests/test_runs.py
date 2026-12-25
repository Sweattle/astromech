from __future__ import annotations

from datetime import timedelta

import pytest

from astromech.ledger import FenceError
from astromech.models import Reversibility, RunbookDefinition, Stage
from astromech.runs import (
    RunLog,
    RunMismatchError,
    RunRecord,
    RunState,
    UnknownRunError,
    run_key,
)
from astromech.tablestore import AzureTableRunStore
from tests.doubles import FakeClock, FakeTableBackend, InMemoryRunStore

RB = RunbookDefinition(
    "deploy", (Stage("prep"), Stage("apply", Reversibility.IRREVERSIBLE, gated=True))
)


def _log(store: object | None = None) -> tuple[RunLog, FakeClock]:
    clock = FakeClock()
    return RunLog(store or InMemoryRunStore(), clock), clock  # type: ignore[arg-type]


def _open(log: RunLog, **kw: object) -> RunRecord:
    args: dict[str, object] = dict(
        runbook_id="deploy", run_id="42", resource_id="/r", parameters={"a": "1"},
        started_by="pipeline",
    )
    args.update(kw)
    return log.open(**args)  # type: ignore[arg-type]


def test_run_key_rejects_separator_and_empty() -> None:
    assert run_key("deploy", "42") == "deploy|42"
    with pytest.raises(ValueError):
        run_key("deploy", "4|2")
    with pytest.raises(ValueError):
        run_key("deploy", "")


def test_open_creates_then_returns_the_same_run() -> None:
    log, _ = _log()
    first = _open(log)
    assert first.state is RunState.RUNNING and first.version == 0
    assert _open(log) == first
    with pytest.raises(RunMismatchError):
        _open(log, parameters={"a": "2"})
    with pytest.raises(RunMismatchError):
        _open(log, resource_id="/other")


def test_set_state_is_fenced() -> None:
    log, _ = _log()
    _open(log)
    rec = log.set_state("deploy", "42", fencing_token=2, state=RunState.FAILED,
                        current_stage="prep", last_error="boom")
    assert (rec.state, rec.current_stage, rec.last_error, rec.fencing_token) == (
        RunState.FAILED, "prep", "boom", 2
    )
    with pytest.raises(FenceError):
        log.set_state("deploy", "42", fencing_token=1, state=RunState.SUCCEEDED,
                      current_stage=None, last_error=None)
    with pytest.raises(UnknownRunError):
        log.set_state("deploy", "nope", fencing_token=1, state=RunState.RUNNING,
                      current_stage=None, last_error=None)


def test_table_run_store_round_trips_and_is_version_checked() -> None:
    store = AzureTableRunStore(FakeTableBackend())
    log, clock = _log(store)
    _open(log, run_id="run/with#odd?chars")
    clock.advance(timedelta(minutes=1))
    rec = log.set_state("deploy", "run/with#odd?chars", fencing_token=1,
                        state=RunState.INDETERMINATE, current_stage="apply",
                        last_error="unknown")
    loaded = store.get(rec.key)
    assert loaded == rec
    assert dict(loaded.parameters) == {"a": "1"}
    assert store.update(rec, expected_version=rec.version - 1) is False
    assert store.put_if_absent(rec) is False
    assert store.get("deploy|missing") is None


def test_a_run_saved_before_inputs_became_parameters_still_loads() -> None:
    backend = FakeTableBackend()
    store = AzureTableRunStore(backend)
    rec = _open(_log(store)[0])
    row, etag = backend.get_entity(store._partition(rec.key), "run")
    row["inputs"] = row.pop("parameters")
    backend.replace_entity(
        {**row, "PartitionKey": store._partition(rec.key), "RowKey": "run"}, etag=etag)
    assert store.get(rec.key) == rec


def test_run_rows_and_ledger_rows_can_share_one_table() -> None:
    from astromech.ledger import OperationLedger
    from astromech.tablestore import AzureTableLedgerStore

    backend = FakeTableBackend()
    clock = FakeClock()
    log = RunLog(AzureTableRunStore(backend), clock)
    ledger = OperationLedger(AzureTableLedgerStore(backend), clock)
    _open(log)
    ledger.record_intent(
        runbook_id="deploy", run_id="42", stage=RB.stage("prep"), resource_id="/r",
        intent="x", fencing_token=1, observed_pre_state=None,
    )
    assert log.get("deploy", "42") is not None
    assert ledger.stage_state("deploy", "42", RB.stage("prep"), "/r") is not None


def test_open_pins_a_new_run_and_keeps_an_existing_pin() -> None:
    log, _ = _log()
    first = _open(log, runbook_version="a" * 64, runbook_label="1.0",
                  runbook_sources={"book.py": "1" * 16})
    assert first.runbook_version == "a" * 64 and first.runbook_label == "1.0"
    again = _open(log, runbook_version="b" * 64, runbook_label="2.0",
                  runbook_sources={"book.py": "2" * 16})
    assert again == first  # the caller compares; open never moves a pin
    with pytest.raises(TypeError):
        again.runbook_sources["x"] = "y"  # type: ignore[index]


def test_pin_is_fenced_and_touches_nothing_else() -> None:
    log, _ = _log()
    _open(log, runbook_version="a" * 64)
    log.set_state("deploy", "42", fencing_token=2, state=RunState.WAITING_FOR_APPROVAL,
                  current_stage="apply", last_error=None)
    rec = log.pin("deploy", "42", fencing_token=3, runbook_version="b" * 64,
                  runbook_label="2.0", runbook_sources={"book.py": "2" * 16})
    assert (rec.runbook_version, rec.runbook_label, dict(rec.runbook_sources)) == (
        "b" * 64, "2.0", {"book.py": "2" * 16})
    assert (rec.state, rec.current_stage, rec.fencing_token) == (
        RunState.WAITING_FOR_APPROVAL, "apply", 3)
    with pytest.raises(FenceError):
        log.pin("deploy", "42", fencing_token=1, runbook_version="c" * 64,
                runbook_label=None, runbook_sources={})


def test_table_run_store_round_trips_the_pin_and_reads_old_rows() -> None:
    backend = FakeTableBackend()
    store = AzureTableRunStore(backend)
    log, _ = _log(store)
    rec = _open(log, runbook_version="a" * 64, runbook_label="1.0",
                runbook_sources={"pkg/book.py": "1" * 16, "(declaration)": "2" * 16})
    assert store.get(rec.key) == rec
    old = _open(log, run_id="old")  # a row written before pins existed
    loaded = store.get(old.key)
    assert loaded is not None and loaded.runbook_version is None
    assert loaded.runbook_label is None and dict(loaded.runbook_sources) == {}
