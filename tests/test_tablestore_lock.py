from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from astromech.locking import FencedLock, FencingError
from astromech.sqlitestore import SqliteTableBackend
from astromech.tablestore import AzureTableLockStore
from tests.doubles import FakeClock, FakeTableBackend

_T0 = datetime(2026, 7, 21, 12, 0, 0, tzinfo=timezone.utc)
_T1 = _T0 + timedelta(minutes=5)
_T2 = _T0 + timedelta(minutes=10)


@pytest.fixture(params=["fake", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> AzureTableLockStore:
    """The store over each back end: the in-memory double and a SQLite file."""
    if request.param == "fake":
        return AzureTableLockStore(FakeTableBackend())
    backend = SqliteTableBackend(tmp_path / "state.db", "astromech")
    backend.create_table()
    return AzureTableLockStore(backend)


def test_insert_new_key_succeeds_and_is_readable(store: AzureTableLockStore) -> None:
    assert store.insert("run1|apply", 1, _T1) is True
    assert store.read("run1|apply") == (1, _T1)


def test_insert_existing_key_returns_false(store: AzureTableLockStore) -> None:
    store.insert("k", 1, _T1)
    assert store.insert("k", 1, _T1) is False


def test_read_absent_key_returns_none(store: AzureTableLockStore) -> None:
    assert store.read("nope") is None


def test_replace_with_matching_snapshot_updates_row(store: AzureTableLockStore) -> None:
    store.insert("k", 1, _T1)
    ok = store.replace("k", 2, _T2, expected_token=1, expected_expires_at=_T1)
    assert ok is True
    assert store.read("k") == (2, _T2)


def test_replace_with_wrong_snapshot_returns_false_and_does_not_write(
    store: AzureTableLockStore
) -> None:
    store.insert("k", 1, _T1)
    ok = store.replace("k", 99, _T2, expected_token=7, expected_expires_at=_T1)
    assert ok is False
    assert store.read("k") == (1, _T1)


def test_replace_on_absent_row_returns_false(store: AzureTableLockStore) -> None:
    ok = store.replace("k", 2, _T2, expected_token=1, expected_expires_at=_T1)
    assert ok is False


def test_key_with_forbidden_chars_is_encoded_and_round_trips(
    store: AzureTableLockStore
) -> None:
    rid = "/subscriptions/0/resourceGroups/rg/providers/Example.Provider/things/s"
    assert store.insert(rid, 1, _T1) is True
    assert store.read(rid) == (1, _T1)


def test_fencedlock_over_table_store_released_lease_cannot_renew(
    store: AzureTableLockStore
) -> None:
    # The load-bearing snapshot-CAS invariant must survive the real Table translation.
    lock = FencedLock(store, FakeClock())
    lease = lock.acquire("k", timedelta(minutes=5))
    lock.release(lease)
    with pytest.raises(FencingError):
        lock.renew(lease, timedelta(minutes=5))


def test_fencedlock_over_table_store_expired_takeover_bumps_token(
    store: AzureTableLockStore
) -> None:
    clock = FakeClock()
    lock = FencedLock(store, clock)
    lock.acquire("k", timedelta(minutes=5))
    clock.advance(timedelta(minutes=6))
    lease2 = lock.acquire("k", timedelta(minutes=5))
    assert lease2.token == 2
