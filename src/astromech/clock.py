"""Injectable clock seam so time-dependent logic is deterministically testable."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    """The time source every time-dependent component depends on."""

    def now(self) -> datetime:
        """Return the current time as a timezone-aware UTC `datetime`."""
        ...


class SystemClock:
    """Production `Clock` returning the current timezone-aware UTC time."""

    def now(self) -> datetime:
        """Return `datetime.now(timezone.utc)`."""
        return datetime.now(timezone.utc)


class Sleeper(Protocol):
    """An injectable async delay seam, separate from `Clock` (which only reads
    `now()`), so async cadence-driven loops are deterministic in tests. (The
    Runner's lease heartbeat is a plain thread, see `leasekeeper.LeaseKeeper`.)"""

    async def sleep(self, seconds: float) -> None:
        """Suspend the caller for `seconds`, yielding to the event loop."""
        ...


class AsyncSleeper:
    """Production `Sleeper` backed by `asyncio.sleep`."""

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
