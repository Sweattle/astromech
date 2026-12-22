from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from astromech.ledger import LedgerRecord, OperationLedger
from astromech.models import OperationState
from astromech.sqlitestore import SqliteTableBackend
from astromech.tablestore import AzureTableLedgerStore
from tests.doubles import FakeClock, FakeTableBackend
from tests.stages import APPLY, DRAIN

_NOW = datetime(2026, 7, 21, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(params=["fake", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> AzureTableLedgerStore:
    """The store over each back end: the in-memory double and a SQLite file."""
    if request.param == "fake":
        return AzureTableLedgerStore(FakeTableBackend())
    backend = SqliteTableBackend(tmp_path / "state.db", "astromech")
    backend.create_table()
    return AzureTableLedgerStore(backend)


def _record(**over: object) -> LedgerRecord:
    base: dict[str, object] = dict(
        runbook_id="sample", run_id="run1",
        stage=APPLY,
        resource_id="/subscriptions/0/things/s",
        intent="force-apply",
        fencing_token=7,
        state=OperationState.INTENDED,
        version=0,
    )
    base.update(over)
    return LedgerRecord(**base)  # type: ignore[arg-type]


def test_put_if_absent_then_get_round_trips_full_record(
    store: AzureTableLedgerStore
) -> None:
    rec = _record(
        observed_pre_state="secondary",
        expected_post_condition="primary",
        artifact_digest="sha256:abc",
        created_at=_NOW,
        updated_at=_NOW,
    )
    assert store.put_if_absent(rec) is True
    got = store.get(rec.key)
    assert got == rec


def test_put_if_absent_duplicate_returns_false(store: AzureTableLedgerStore) -> None:
    rec = _record()
    store.put_if_absent(rec)
    assert store.put_if_absent(rec) is False


def test_get_absent_returns_none(store: AzureTableLedgerStore) -> None:
    assert store.get("sample|run1|apply|/x") is None


def test_update_with_matching_version_succeeds(store: AzureTableLedgerStore) -> None:
    rec = _record()
    store.put_if_absent(rec)
    moved = LedgerRecord(
        runbook_id=rec.runbook_id, run_id=rec.run_id,
        stage=rec.stage,
        resource_id=rec.resource_id,
        intent=rec.intent,
        fencing_token=rec.fencing_token,
        state=OperationState.IN_PROGRESS,
        version=1,
    )
    assert store.update(moved, expected_version=0) is True
    got = store.get(rec.key)
    assert got is not None
    assert got.state is OperationState.IN_PROGRESS
    assert got.version == 1


def test_update_with_wrong_version_returns_false_and_does_not_write(
    store: AzureTableLedgerStore
) -> None:
    rec = _record()
    store.put_if_absent(rec)
    moved = _record(state=OperationState.FAILED, version=1)
    assert store.update(moved, expected_version=5) is False
    got = store.get(rec.key)
    assert got is not None
    assert got.state is OperationState.INTENDED


def test_update_absent_row_returns_false(store: AzureTableLedgerStore) -> None:
    assert store.update(_record(version=1), expected_version=0) is False


def test_none_optionals_round_trip_as_none(store: AzureTableLedgerStore) -> None:
    rec = _record()  # all optionals default None
    store.put_if_absent(rec)
    got = store.get(rec.key)
    assert got is not None
    assert got.observed_pre_state is None
    assert got.artifact_digest is None
    assert got.created_at is None


def test_put_if_absent_rejects_pipe_in_run_id(store: AzureTableLedgerStore) -> None:
    # The `|` separator is reserved; a run_id carrying it would mis-split on
    # get() and orphan the row. The store must enforce the canonical invariant
    # on the write path, not silently persist an unreachable record.
    with pytest.raises(ValueError):
        store.put_if_absent(_record(run_id="run|1"))


def test_put_if_absent_rejects_pipe_in_resource_id(store: AzureTableLedgerStore) -> None:
    with pytest.raises(ValueError):
        store.put_if_absent(_record(resource_id="/servers/a|b"))


def test_update_rejects_pipe_in_key_component(store: AzureTableLedgerStore) -> None:
    with pytest.raises(ValueError):
        store.update(_record(run_id="run|1", version=1), expected_version=0)


def test_get_rejects_wrong_typed_required_string() -> None:
    # Corrupt storage must fail loudly, not be silently coerced via str().
    backend = FakeTableBackend()
    store = AzureTableLedgerStore(backend)
    rec = _record()
    store.put_if_absent(rec)
    (row_key,) = list(backend._rows)
    props, etag = backend._rows[row_key]
    props["intent"] = 123
    backend._rows[row_key] = (props, etag)
    with pytest.raises(TypeError):
        store.get(rec.key)


def test_get_rejects_bool_for_int_field() -> None:
    # bool is a subclass of int; a True stored where an int is expected must not
    # sneak through as 1.
    backend = FakeTableBackend()
    store = AzureTableLedgerStore(backend)
    rec = _record()
    store.put_if_absent(rec)
    (row_key,) = list(backend._rows)
    props, etag = backend._rows[row_key]
    props["version"] = True
    backend._rows[row_key] = (props, etag)
    with pytest.raises(TypeError):
        store.get(rec.key)


def test_operationledger_lifecycle_over_table_store(store: AzureTableLedgerStore) -> None:
    # Faithful drop-in: a full intent -> begin -> complete lifecycle through the
    # real Table translation, with post-condition verification.
    ledger = OperationLedger(store, FakeClock())
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1",
        stage=APPLY,
        resource_id="/subscriptions/0/things/s",
        intent="force-apply",
        fencing_token=3,
        observed_pre_state="secondary",
        expected_post_condition="primary",
    )
    rec = ledger.begin(rec, fencing_token=3)
    rec = ledger.complete(rec, fencing_token=3, observed_post_state="primary")
    assert rec.state is OperationState.COMPLETED
    assert (
        ledger.stage_state("sample", "run1", APPLY, "/subscriptions/0/things/s")
        is OperationState.COMPLETED
    )


def test_resume_over_table_store_rebinds_in_progress_record(
    store: AzureTableLedgerStore
) -> None:
    ledger = OperationLedger(store, FakeClock())
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1",
        stage=DRAIN,
        resource_id="node-1",
        intent="stop",
        fencing_token=1,
        observed_pre_state=None,
    )
    ledger.begin(rec, fencing_token=1)
    resumed = ledger.resume("sample", "run1", DRAIN, "node-1", fencing_token=2)
    assert resumed is not None
    assert resumed.fencing_token == 2
    assert resumed.state is OperationState.IN_PROGRESS


def test_lro_token_round_trips(store: AzureTableLedgerStore) -> None:
    base = _record()
    rec = replace(base, state=OperationState.IN_PROGRESS, version=1, lro_token="ct-xyz")
    assert store.put_if_absent(rec) is True
    got = store.get(rec.key)
    assert got is not None
    assert got.lro_token == "ct-xyz"


def test_lro_token_absent_restores_as_none(store: AzureTableLedgerStore) -> None:
    rec = _record()  # no lro_token
    store.put_if_absent(rec)
    got = store.get(rec.key)
    assert got is not None
    assert got.lro_token is None


def test_round_trip_keeps_the_declared_stage_policy(store: AzureTableLedgerStore) -> None:
    rec = _record()
    assert store.put_if_absent(rec)
    loaded = store.get(rec.key)
    assert loaded is not None
    assert loaded.stage == rec.stage
    assert loaded.stage.irreversible is rec.stage.irreversible
    assert loaded.stage.gated is rec.stage.gated


def test_last_error_round_trips(store: AzureTableLedgerStore) -> None:
    rec = _record(state=OperationState.IN_PROGRESS, last_error="RuntimeError: boom")
    store.put_if_absent(rec)
    got = store.get(rec.key)
    assert got is not None and got.last_error == "RuntimeError: boom"
