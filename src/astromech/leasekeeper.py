"""Keeps a lease alive while a run works, and answers "is it still mine?".

A long step (a blocking poller, a native tool with an hour-long timeout) easily
outlives a normal lease TTL. `LeaseKeeper` renews the lease on a background
thread, by default every TTL/3, and `ensure_held()` is the check the runner makes
right before every side effect: it fails if a renewal was refused, if the lease
has expired locally, or if the store no longer shows this lease as the holder.

Once the lease is lost the keeper never gets it back. The worker must stop; a
newer worker owns the resource now.
"""

from __future__ import annotations

import logging
import threading
from datetime import timedelta
from types import TracebackType

from .clock import Clock
from .locking import FencedLock, FencingError, Lease

_log = logging.getLogger(__name__)


class LeaseLostError(Exception):
    """The worker no longer holds its lease and must stop acting."""


class LeaseKeeper:
    """Renews `lease` in the background and guards side effects with it.

    Use it as a context manager: entering starts the heartbeat, leaving stops it
    and releases the lease (unless it was already lost).
    """

    def __init__(
        self,
        lock: FencedLock,
        lease: Lease,
        ttl: timedelta,
        clock: Clock,
        *,
        renew_every: timedelta | None = None,
    ) -> None:
        if ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        self._lock = lock
        self._lease = lease
        self._ttl = ttl
        self._clock = clock
        self._renew_every = renew_every if renew_every is not None else ttl / 3
        if not timedelta(0) < self._renew_every < ttl:
            raise ValueError("renew_every must be positive and shorter than ttl")
        self._mutex = threading.Lock()
        self._lost: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def lease(self) -> Lease:
        """The current lease (its expiry moves forward with each renewal)."""
        with self._mutex:
            return self._lease

    @property
    def fencing_token(self) -> int:
        """The lease's fencing token; constant for the keeper's lifetime."""
        return self._lease.token

    @property
    def lost(self) -> bool:
        """True once the lease is known to be lost."""
        with self._mutex:
            return self._lost is not None

    def beat(self) -> bool:
        """Renew once. Return False if the lease is lost (now or earlier).

        A refused renewal (`FencingError`) means another worker took over: the
        lease is lost for good. Any other error (for example a network blip) is
        logged and tolerated; if renewals keep failing, the lease simply expires
        and `ensure_held` starts failing.
        """
        with self._mutex:
            if self._lost is not None:
                return False
            try:
                self._lease = self._lock.renew(self._lease, self._ttl)
            except FencingError as exc:
                self._lost = f"lease renewal refused: {exc}"
                _log.warning("lease %s lost: %s", self._lease.key, exc)
                return False
            except Exception as exc:  # transient: retry on the next beat
                _log.warning("lease %s renewal failed: %r", self._lease.key, exc)
            return True

    def ensure_held(self) -> None:
        """Raise `LeaseLostError` unless the lease is still live and ours."""
        with self._mutex:
            if self._lost is None:
                if self._lease.expires_at <= self._clock.now():
                    self._lost = "lease expired before it could be renewed"
                elif not self._lock.is_held(self._lease):
                    self._lost = "store no longer shows this lease as the holder"
            if self._lost is not None:
                raise LeaseLostError(f"lease {self._lease.key!r}: {self._lost}")

    def _run(self) -> None:
        interval = self._renew_every.total_seconds()
        while not self._stop.wait(interval):
            if not self.beat():
                return

    def start(self) -> None:
        """Start the background heartbeat thread (idempotent)."""
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name=f"lease-keeper:{self._lease.key}", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop the heartbeat, then release the lease if it is still ours."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        with self._mutex:
            if self._lost is not None:
                return
            try:
                self._lock.release(self._lease)
            except Exception as exc:  # never mask the run's own outcome
                _log.warning("lease %s release failed: %r", self._lease.key, exc)
            self._lost = "released"

    def __enter__(self) -> LeaseKeeper:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
