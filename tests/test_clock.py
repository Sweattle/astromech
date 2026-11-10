from __future__ import annotations

import asyncio
from datetime import timezone

from astromech.clock import AsyncSleeper, Sleeper, SystemClock


def test_system_clock_is_timezone_aware_utc() -> None:
    now = SystemClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timezone.utc.utcoffset(now)


def test_async_sleeper_satisfies_protocol() -> None:
    sleeper: Sleeper = AsyncSleeper()
    assert hasattr(sleeper, "sleep")


async def test_async_sleeper_awaits_the_event_loop() -> None:
    sleeper = AsyncSleeper()
    # A zero-second sleep must return promptly without raising.
    await asyncio.wait_for(sleeper.sleep(0), timeout=1.0)
