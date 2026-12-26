from __future__ import annotations

import contextlib
import threading
import time
from datetime import timedelta

import pytest

from astromech.leasekeeper import LeaseCheckError, LeaseKeeper, LeaseLostError
from astromech.locking import FencedLock, Lease
from tests.doubles import FakeClock, InMemoryLockStore

TTL = timedelta(minutes=3)
KEY = "/subscriptions/0/things/db"


def _setup() -> tuple[FakeClock, InMemoryLockStore, FencedLock]:
    clock = FakeClock()
    store = InMemoryLockStore()
    return clock, store, FencedLock(store, clock)


def test_is_held_reads_the_store() -> None:
    clock, _, lock = _setup()
    lease = lock.acquire(KEY, TTL)
    assert lock.is_held(lease) is True
    clock.advance(TTL)
    assert lock.is_held(lease) is False  # expired
    other = lock.acquire(KEY, TTL)
    assert lock.is_held(other) is True
    assert lock.is_held(lease) is False  # superseded


def test_default_cadence_is_a_third_of_the_ttl() -> None:
    clock, _, lock = _setup()
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    assert keeper._renew_every == timedelta(minutes=1)
    with pytest.raises(ValueError):
        LeaseKeeper(lock, keeper.lease, TTL, clock, renew_every=TTL)


def test_beat_moves_the_expiry_forward() -> None:
    clock, _, lock = _setup()
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    first = keeper.lease.expires_at
    clock.advance(timedelta(minutes=1))
    assert keeper.beat() is True
    assert keeper.lease.expires_at == first + timedelta(minutes=1)
    assert keeper.lease.token == 1
    keeper.ensure_held()


def test_a_takeover_is_detected_and_is_final() -> None:
    clock, store, lock = _setup()
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    clock.advance(TTL)  # missed renewals: expired
    FencedLock(store, clock).acquire(KEY, TTL)  # another worker takes over
    with pytest.raises(LeaseLostError):
        keeper.ensure_held()
    assert keeper.beat() is False
    assert keeper.lost is True


def test_refused_renewal_marks_the_lease_lost() -> None:
    clock, store, lock = _setup()
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    clock.advance(TTL)
    FencedLock(store, clock).acquire(KEY, TTL)
    assert keeper.beat() is False
    with pytest.raises(LeaseLostError, match="renewal refused"):
        keeper.ensure_held()


def test_store_showing_another_holder_fails_the_check_even_before_expiry() -> None:
    clock, store, lock = _setup()
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    store._rows[KEY] = (9, clock.now() + TTL)  # someone rewrote the row
    with pytest.raises(LeaseLostError, match="no longer shows"):
        keeper.ensure_held()


class _FlakyLock(FencedLock):
    def __init__(self, store: InMemoryLockStore, clock: FakeClock) -> None:
        super().__init__(store, clock)
        self.fail_next = 0
        self.fail_reads = 0
        self.slow_read = timedelta(0)  # how long a failing read takes
        self.renewals = 0

    def renew(self, lease, ttl):  # type: ignore[no-untyped-def]
        self.renewals += 1
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("network blip")
        return super().renew(lease, ttl)

    def is_held(self, lease: Lease) -> bool:
        if self.fail_reads:
            self.fail_reads -= 1
            assert isinstance(self._clock, FakeClock)
            self._clock.advance(self.slow_read)
            raise ConnectionError("network blip")
        return super().is_held(lease)


def test_a_failed_read_is_not_a_lost_lease() -> None:
    clock = FakeClock()
    lock = _FlakyLock(InMemoryLockStore(), clock)
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    lock.fail_reads = 1
    with pytest.raises(LeaseCheckError, match="ConnectionError: network blip"):
        keeper.ensure_held()
    assert keeper.lost is False
    keeper.ensure_held()  # the next read works: still ours


def test_waiting_rides_over_failed_reads_only_until_the_lease_runs_out() -> None:
    clock = FakeClock()
    lock = _FlakyLock(InMemoryLockStore(), clock)
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    lock.fail_reads = 2
    keeper.ensure_not_lost()
    clock.advance(TTL)  # no renewal got through either
    with pytest.raises(LeaseLostError, match="expired"):
        keeper.ensure_not_lost()


def test_a_lease_that_runs_out_during_a_failing_read_is_lost() -> None:
    clock = FakeClock()
    lock = _FlakyLock(InMemoryLockStore(), clock)
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    lock.fail_reads, lock.slow_read = 1, TTL
    with pytest.raises(LeaseLostError, match="expired"):
        keeper.ensure_not_lost()


def test_waiting_still_notices_a_takeover() -> None:
    clock, store, lock = _setup()
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    store._rows[KEY] = (9, clock.now() + TTL)
    with pytest.raises(LeaseLostError, match="no longer shows"):
        keeper.ensure_not_lost()


def test_a_transient_renewal_error_is_tolerated() -> None:
    clock = FakeClock()
    lock = _FlakyLock(InMemoryLockStore(), clock)
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)
    lock.fail_next = 1
    assert keeper.beat() is True
    keeper.ensure_held()
    assert keeper.beat() is True


def test_the_clock_is_read_on_time_while_a_store_call_hangs() -> None:
    clock = FakeClock()
    hung, let_go = threading.Event(), threading.Event()

    class Hangs(FencedLock):
        def is_held(self, lease: Lease) -> bool:
            hung.set()
            let_go.wait(10)
            return True

    lock = Hangs(InMemoryLockStore(), clock)
    keeper = LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock)

    def read() -> None:
        with contextlib.suppress(LeaseLostError):
            keeper.ensure_held()

    reader = threading.Thread(target=read)
    reader.start()
    try:
        assert hung.wait(10)
        keeper.ensure_in_date()  # answers although the read is still out
        clock.advance(TTL - timedelta(seconds=4))
        with pytest.raises(LeaseLostError, match="expired"):
            keeper.ensure_in_date()  # a little before the lease really ends
    finally:
        let_go.set()
        reader.join()


def test_stop_releases_so_the_next_worker_gets_in_at_once() -> None:
    clock, store, lock = _setup()
    with LeaseKeeper(lock, lock.acquire(KEY, TTL), TTL, clock) as keeper:
        keeper.ensure_held()
    with pytest.raises(LeaseLostError):
        keeper.ensure_held()
    assert FencedLock(store, clock).acquire(KEY, TTL).token == 2


def test_background_thread_renews_while_work_runs() -> None:
    clock = FakeClock()
    lock = _FlakyLock(InMemoryLockStore(), clock)
    ttl = timedelta(seconds=3)
    keeper = LeaseKeeper(
        lock, lock.acquire(KEY, ttl), ttl, clock, renew_every=timedelta(seconds=0.01)
    )
    with keeper:
        deadline = time.monotonic() + 60
        while lock.renewals < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert lock.renewals >= 3
    assert not any(t.name.startswith("lease-keeper") for t in threading.enumerate())
