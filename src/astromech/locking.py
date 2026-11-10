"""Single-holder lease lock with monotonic fencing tokens.

`FencedLock` guarantees that only one *valid* lease exists for a key at a time and
that each grant carries a strictly increasing fencing token. Fencing only
prevents stale-holder writes when the downstream store it guards also rejects a
lower token — the lock issues and orders the tokens; the resource being protected
must honour them. See ``docs/core-spine-components.md`` for the conceptual
overview and ``docs/api-reference.md`` for the full API reference.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from .clock import Clock


class LockError(Exception):
    """Base class for all lock-related failures."""


class LockConflictError(LockError):
    """Raised when a live lease is already held (or was taken concurrently)."""


class FencingError(LockError):
    """Raised when a caller's lease snapshot is no longer current.

    Covers any superseded snapshot — a bumped token, or the same token with a
    changed expiry (e.g. after the lease was released or renewed elsewhere).
    """


@dataclass(frozen=True)
class Lease:
    """A granted, time-limited claim to a lock.

    Attributes:
        key: The lock identifier this lease was granted for.
        token: Monotonic fencing token; only ever increases across grants of the
            same key, so a lower token proves the holder is stale.
        expires_at: UTC instant after which the lease is considered expired and
            may be taken over by another worker.
    """

    key: str
    token: int
    expires_at: datetime


class LockStore(Protocol):
    """Conditional-write seam. `insert`/`replace` are the ONLY mutators, so
    acquisition never does a bare read-then-write. Mapping to the real Azure
    Table impl:
      - `insert`  -> Insert Entity; entity-exists => HTTP 409 => returns False.
      - `replace(expected_token=, expected_expires_at=)` -> optimistic-concurrency
        replace conditioned on the EXACT row snapshot the caller observed. Azure
        Table If-Match matches on the server ETag, so the real impl reads the row,
        verifies the stored `(token, expires_at)` still equals the expected
        snapshot, then issues a Merge/Replace with If-Match:<that row's ETag>
        (mismatch => HTTP 412 => returns False). Guarding on the full snapshot --
        not the token alone -- is load-bearing: it makes `release` TERMINAL (a
        released handle's expiry no longer matches, so it cannot renew itself back
        to life) and stops a taker that observed an expired snapshot from stomping
        a renewal that changed the expiry under the same token. The real store must
        preserve this "return False on ANY concurrent modification" contract."""

    def read(self, key: str) -> tuple[int, datetime] | None:
        """Return the stored ``(token, expires_at)``, or None if the key is absent."""
        ...

    def insert(self, key: str, token: int, expires_at: datetime) -> bool:
        """Create the key. Return True if inserted, False if it already exists."""
        ...

    def replace(
        self,
        key: str,
        token: int,
        expires_at: datetime,
        *,
        expected_token: int,
        expected_expires_at: datetime,
    ) -> bool:
        """Snapshot compare-and-set.

        Replace the row with ``(token, expires_at)`` only if the stored value
        still equals ``(expected_token, expected_expires_at)``. Return True on
        success, False on any concurrent modification.
        """
        ...


class FencedLock:
    """Acquire, renew, and release a single-holder lease over a `LockStore`.

    All mutations go through the store's conditional-write primitives, so no
    operation ever does a bare read-then-write. Time is read from the injected
    `Clock`, making expiry and takeover deterministically testable.
    """

    def __init__(self, store: LockStore, clock: Clock) -> None:
        self._store = store
        self._clock = clock

    def acquire(self, key: str, ttl: timedelta) -> Lease:
        """Acquire the lease for `key`, valid for `ttl`.

        A brand-new key is claimed with token 1. If a lease already exists it is
        taken over only when expired, and the takeover bumps the fencing token
        under a snapshot compare-and-set so a concurrent taker or renewal cannot
        also succeed.

        Args:
            key: The lock identifier to claim.
            ttl: How long the granted lease should remain valid.

        Returns:
            The granted `Lease`.

        Raises:
            LockConflictError: If a live lease is held, or the key was claimed or
                taken over concurrently.
        """
        now = self._clock.now()
        expires_at = now + ttl
        # 1. First writer wins token 1 via an atomic insert.
        if self._store.insert(key, 1, expires_at):
            return Lease(key=key, token=1, expires_at=expires_at)
        # 2. A row already exists. Only take over if its lease has expired.
        current = self._store.read(key)
        if current is None:
            raise LockConflictError(f"lock {key!r} contended")
        held_token, held_expiry = current
        if held_expiry > now:
            raise LockConflictError(
                f"lock {key!r} held until {held_expiry.isoformat()}"
            )
        # 3. Expired: bump the token, but guard on the EXACT snapshot we read so
        #    a concurrent taker OR a renewal cannot also succeed (snapshot CAS).
        if self._store.replace(
            key,
            held_token + 1,
            expires_at,
            expected_token=held_token,
            expected_expires_at=held_expiry,
        ):
            return Lease(key=key, token=held_token + 1, expires_at=expires_at)
        raise LockConflictError(f"lock {key!r} taken over concurrently")

    def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend `lease` by a fresh `ttl`, keeping the same fencing token.

        Args:
            lease: The lease to extend; must still be the current holder.
            ttl: New validity window measured from now.

        Returns:
            A new `Lease` with the same token and an updated expiry.

        Raises:
            FencingError: If the lease's snapshot no longer matches the store
                (superseded, taken over, or already released).
        """
        expires_at = self._clock.now() + ttl
        if not self._store.replace(
            lease.key,
            lease.token,
            expires_at,
            expected_token=lease.token,
            expected_expires_at=lease.expires_at,
        ):
            raise FencingError(f"stale fencing token for {lease.key!r}")
        return Lease(key=lease.key, token=lease.token, expires_at=expires_at)

    def is_held(self, lease: Lease) -> bool:
        """Return True only if `lease` is still the live holder.

        Reads the store: the stored ``(token, expires_at)`` must still equal the
        lease's snapshot, and that expiry must be in the future. This is the
        "is the lease still mine?" check to make right before a side effect.
        """
        current = self._store.read(lease.key)
        if current != (lease.token, lease.expires_at):
            return False
        return lease.expires_at > self._clock.now()

    def release(self, lease: Lease) -> None:
        """Release `lease` by tombstoning it (expiry set to now).

        The monotonic token is preserved so future grants keep increasing.
        Guarding on the held snapshot makes release terminal for this handle:
        once released, its changed expiry fences it out of any later renew.

        Args:
            lease: The lease to release; must still be the current holder.

        Raises:
            FencingError: If the lease's snapshot no longer matches the store
                (already superseded, taken over, or released).
        """
        # Tombstone: keep the monotonic token, set expiry to now so it is free.
        # Guarding on the held snapshot makes release terminal for this handle --
        # once released, the changed expiry fences the handle out of a later renew.
        if not self._store.replace(
            lease.key,
            lease.token,
            self._clock.now(),
            expected_token=lease.token,
            expected_expires_at=lease.expires_at,
        ):
            raise FencingError(f"stale fencing token for {lease.key!r}")
