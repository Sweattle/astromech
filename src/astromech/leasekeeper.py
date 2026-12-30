"""Keeps a lease alive while a run works, and answers "is it still mine?".

A long step (a blocking poller, a native tool with an hour-long timeout) easily
outlives a normal lease TTL. `LeaseKeeper` renews the lease on a background
thread, by default every TTL/3, and `ensure_held()` is the check the runner makes
right before every side effect: it fails if a renewal was refused, if the lease
has expired locally, or if the store no longer shows this lease as the holder.

"Lost" and "could not check" are kept apart. A store that cannot be read for a
moment says nothing about who holds the lease, so that raises `LeaseCheckError`,
not `LeaseLostError`. Before a side effect both mean "do not act". While waiting
on work that is already under way, `ensure_not_lost()` rides over a failed read
for as long as the lease is still in date.

A store call can also hang, for longer than the lease lasts. `ensure_in_date()`
only looks at the clock and never waits for a store call, so work that must stop
when the lease runs out can be stopped on time.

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

# `ensure_in_date` gives up this long before the lease runs out (or a tenth of
# the lease, if that is shorter), so there is time to stop what is running.
_STOP_MARGIN = timedelta(seconds=5)


class LeaseLostError(Exception):
    """The worker no longer holds its lease and must stop acting."""


class LeaseCheckError(Exception):
    """The store could not be asked who holds the lease. The lease has not run
    out, so it is probably still ours, but that is not proof enough to act on."""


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
        # Only one store call at a time: a renewal changes what a read must find.
        # It may be held for as long as a store call takes.
        self._store_calls = threading.Lock()
        # Guards the fields below. Never held during a store call. Take
        # `_store_calls` first when both are needed.
        self._mutex = threading.Lock()
        self._lost: str | None = None
        # Set when there is nothing of ours in the store to release.
        self._gone = False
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
        with self._store_calls:
            if self.lost:
                return False
            lease = self.lease
            try:
                renewed = self._lock.renew(lease, self._ttl)
            except FencingError as exc:
                self._lose_for_good(f"lease renewal refused: {exc}")
                _log.warning("lease %s lost: %s", lease.key, exc)
            except Exception as exc:  # transient: retry on the next beat
                _log.warning("lease %s renewal failed: %r", lease.key, exc)
            else:
                with self._mutex:
                    self._lease = renewed
            return not self.lost

    def ensure_held(self) -> None:
        """Return only if the lease is live and the store shows it as ours.

        Raises:
            LeaseLostError: The lease is lost, for good.
            LeaseCheckError: The store could not be read. Nothing is known to
                be wrong; a later check may pass.
        """
        with self._store_calls:
            self._check_clock()
            lease = self.lease
            try:
                held = self._lock.is_held(lease)
            except Exception as exc:
                # The read may have taken a while to fail: look at the clock
                # again before calling the lease merely unchecked.
                self._check_clock()
                raise LeaseCheckError(
                    f"lease {lease.key!r}: could not check it is still held: "
                    f"{type(exc).__name__}: {exc}") from exc
            if not held:
                self._lose_for_good("store no longer shows this lease as the holder")
            self._check_clock()

    def ensure_not_lost(self) -> None:
        """Raise `LeaseLostError` if the lease is lost; tolerate a failed read.

        For waiting on work that is already under way, where stopping because
        of one failed read would do harm. If reads and renewals keep failing,
        the lease runs out and this raises. Before a side effect, use
        `ensure_held`.
        """
        try:
            self.ensure_held()
        except LeaseCheckError as exc:
            _log.warning("%s", exc)

    def ensure_in_date(self) -> None:
        """Raise `LeaseLostError` if the lease is lost or about to run out.

        Asks nobody and waits for nothing, so it answers on time even while a
        store call hangs. Nobody else can take the lease before it runs out.
        """
        self._check_clock(margin=min(_STOP_MARGIN, self._ttl / 10))

    def _check_clock(self, margin: timedelta = timedelta(0)) -> None:
        """Raise `LeaseLostError` if the lease is lost, or runs out within `margin`."""
        with self._mutex:
            if self._lost is None and self._lease.expires_at - margin <= self._clock.now():
                self._lost = "lease expired before it could be renewed"
            if self._lost is not None:
                raise LeaseLostError(f"lease {self._lease.key!r}: {self._lost}")

    def _lose_for_good(self, reason: str) -> None:
        """Mark the lease lost, with nothing left to release. The first reason stands."""
        with self._mutex:
            self._gone = True
            if self._lost is None:
                self._lost = reason

    def _run(self) -> None:
        interval = self._renew_every.total_seconds()
        while not self._stop.wait(interval):
            if not self.beat():
                return

    def start(self) -> None:
        """Start the background heartbeat thread (idempotent)."""
        if self._thread is None:
            thread = threading.Thread(
                target=self._run, name=f"lease-keeper:{self._lease.key}", daemon=True
            )
            thread.start()
            self._thread = thread

    def stop(self) -> None:
        """Stop the heartbeat, then release the lease if it is still ours.

        A lease given up on by the clock may be ours all the same: a renewal that
        was under way can still have gone through. Left alone, it would keep
        everybody out for as long as it lasts.
        """
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        with self._store_calls:
            lease = self.lease
            if self._gone or lease.expires_at <= self._clock.now():
                return
            try:
                self._lock.release(lease)
            except Exception as exc:  # never mask the run's own outcome
                _log.warning("lease %s release failed: %r", lease.key, exc)
            self._lose_for_good("released")

    def __enter__(self) -> LeaseKeeper:
        try:
            self.start()
        except BaseException:
            self.stop()  # nobody will leave the block, so release the lease here
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
