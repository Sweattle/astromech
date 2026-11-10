from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from astromech.locking import (
    FencedLock,
    FencingError,
    Lease,
    LockConflictError,
)
from tests.doubles import FakeClock, InMemoryLockStore


def test_acquire_issues_token_one_then_conflicts_while_held(clock: FakeClock) -> None:
    lock = FencedLock(InMemoryLockStore(), clock)
    lease = lock.acquire("run1|apply", timedelta(minutes=5))
    assert lease.token == 1
    with pytest.raises(LockConflictError):
        lock.acquire("run1|apply", timedelta(minutes=5))


def test_first_writer_wins_token_one_atomically(clock: FakeClock) -> None:
    # Two locks over one shared store race for a fresh key: exactly one gets
    # token 1, the other must NOT get an identical token (atomic insert, not
    # read-then-write).
    store = InMemoryLockStore()
    lock_a = FencedLock(store, clock)
    lock_b = FencedLock(store, clock)
    lease_a = lock_a.acquire("k", timedelta(minutes=5))
    assert lease_a.token == 1
    with pytest.raises(LockConflictError):
        lock_b.acquire("k", timedelta(minutes=5))


def test_expired_lease_can_be_taken_over_with_higher_token(clock: FakeClock) -> None:
    store = InMemoryLockStore()
    lock = FencedLock(store, clock)
    lock.acquire("k", timedelta(minutes=5))
    clock.advance(timedelta(minutes=6))
    lease2 = lock.acquire("k", timedelta(minutes=5))
    assert lease2.token == 2


def test_takeover_loses_cas_race_when_token_bumped_concurrently(
    clock: FakeClock,
) -> None:
    # Cover the CAS-contention branch: the "loser" reads an EXPIRED lease
    # (token 1), but before it can replace, a concurrent "winner" takes the lease
    # over (token -> 2). The loser's guarded replace(if_token=1) must then fail,
    # yielding LockConflictError -- never a second token-2 winner.
    store = InMemoryLockStore()
    FencedLock(store, clock).acquire("k", timedelta(minutes=5))  # token 1
    clock.advance(timedelta(minutes=6))  # lease now expired

    class RacyStore(InMemoryLockStore):
        def __init__(self, inner: InMemoryLockStore) -> None:
            self._rows = inner._rows  # share backing state with the winner
            self._raced = False

        def read(self, key: str) -> tuple[int, datetime] | None:
            snapshot = super().read(key)
            if not self._raced and snapshot is not None:
                self._raced = True
                # Winner slips in between the loser's read and its replace.
                super().replace(
                    key,
                    snapshot[0] + 1,
                    snapshot[1],
                    expected_token=snapshot[0],
                    expected_expires_at=snapshot[1],
                )
            return snapshot

    loser = FencedLock(RacyStore(store), clock)
    with pytest.raises(LockConflictError):
        loser.acquire("k", timedelta(minutes=5))
    row = store.read("k")
    assert row is not None and row[0] == 2  # token stayed at the winner's value


def test_renew_keeps_token_and_extends_expiry(clock: FakeClock) -> None:
    lock = FencedLock(InMemoryLockStore(), clock)
    lease = lock.acquire("k", timedelta(minutes=5))
    clock.advance(timedelta(minutes=1))
    renewed = lock.renew(lease, timedelta(minutes=5))
    assert renewed.token == lease.token
    assert renewed.expires_at > lease.expires_at


def test_stale_lease_cannot_renew_or_release(clock: FakeClock) -> None:
    store = InMemoryLockStore()
    lock = FencedLock(store, clock)
    lease1 = lock.acquire("k", timedelta(minutes=5))
    clock.advance(timedelta(minutes=6))
    lock.acquire("k", timedelta(minutes=5))  # token 2 supersedes
    with pytest.raises(FencingError):
        lock.renew(lease1, timedelta(minutes=5))
    with pytest.raises(FencingError):
        lock.release(lease1)


def test_released_lease_cannot_be_renewed(clock: FakeClock) -> None:
    # Release is TERMINAL for the handle: a released lease must not renew itself
    # back to life, even if no one else acquired the key in between.
    store = InMemoryLockStore()
    lock = FencedLock(store, clock)
    lease = lock.acquire("k", timedelta(minutes=5))
    lock.release(lease)
    with pytest.raises(FencingError):
        lock.renew(lease, timedelta(minutes=5))


def test_release_frees_the_key_for_a_higher_token(clock: FakeClock) -> None:
    # Successful release/reacquire path: after release the key is free and the
    # next acquirer gets a strictly higher (monotonic) token.
    store = InMemoryLockStore()
    lock = FencedLock(store, clock)
    lease1 = lock.acquire("k", timedelta(minutes=5))
    lock.release(lease1)
    lease2 = lock.acquire("k", timedelta(minutes=5))
    assert lease2.token > lease1.token


def test_takeover_cannot_stomp_a_concurrent_renewal(clock: FakeClock) -> None:
    # A taker that observed an EXPIRED snapshot must LOSE its CAS if the holder
    # renewed (extending the expiry under the same token) between the taker's read
    # and its replace. This is exactly what snapshot CAS (token AND expiry) buys:
    # token-only guarding would let the taker stomp a live renewal.
    store = InMemoryLockStore()
    holder = FencedLock(store, clock)
    lease = holder.acquire("k", timedelta(minutes=5))
    clock.advance(timedelta(minutes=6))  # lease now LOOKS expired to a taker

    class RenewingStore(InMemoryLockStore):
        def __init__(
            self, inner: InMemoryLockStore, holder: FencedLock, lease: Lease
        ) -> None:
            self._rows = inner._rows  # share backing state
            self._holder = holder
            self._lease = lease
            self._raced = False

        def read(self, key: str) -> tuple[int, datetime] | None:
            snapshot = super().read(key)
            if not self._raced and snapshot is not None:
                self._raced = True
                # Holder renews after the taker's read: same token, new expiry.
                self._holder.renew(self._lease, timedelta(minutes=5))
            return snapshot

    taker = FencedLock(RenewingStore(store, holder, lease), clock)
    with pytest.raises(LockConflictError):
        taker.acquire("k", timedelta(minutes=5))


def test_lease_is_immutable() -> None:
    lease = Lease(key="k", token=1, expires_at=datetime.now())
    with pytest.raises(Exception):
        lease.token = 2  # type: ignore[misc]
