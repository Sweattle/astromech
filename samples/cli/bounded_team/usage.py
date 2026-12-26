"""The tokens each agent has used on this job so far, for the panel to show.

They are in `<run id>.usage.json`, beside the run's log. Like the log, it is only for
watching: a file that can't be read or written never stops a run.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

from .runlog import RunLog, Speaker

_warnings = logging.getLogger(__name__)
_write_lock = Lock()

_NAMES = {Speaker.PLANNER: "Plan", Speaker.CODER: "Code", Speaker.ENFORCER: "Enforce",
          Speaker.CODE_REVIEWER: "Review", Speaker.RELEASE_MANAGER: "Release",
          Speaker.IMPLEMENTATION_LENS: "Lens Temper", Speaker.TEST_STRATEGY_LENS: "Lens Temper",
          Speaker.RISK_LENS: "Lens Temper"}


def begin(log: RunLog, earlier: str) -> None:
    """Go on from what the job's run before this one used. A run that has already
    counted something keeps its own."""
    before = _read(usage_file(log.path.with_name(f"{earlier}.log")))
    if before["agents"] and not usage_file(log.path).exists():
        _change(log, lambda now: now.update(before, limit=None))


def add(log: RunLog, speaker: Speaker, *, new: int, read: int, cached: int) -> None:
    """One call's tokens. `new` leaves out what came from the cache. `cached` is how
    many of the `read` ones did."""
    def count(now: dict[str, Any]) -> None:
        name = _NAMES[speaker]
        now["agents"][name] = now["agents"].get(name, 0) + new
        now["read"] += read
        now["cached"] += cached
    _change(log, count)


def set_limit(log: RunLog, share: float | None) -> None:
    """How much of what the round may use is gone, from 0 to 1."""
    percent = None if share is None else round(share * 100)
    if _read(usage_file(log.path))["limit"] != percent:
        _change(log, lambda now: now.update(limit=percent))


def usage_file(log: Path) -> Path:
    return log.with_name(log.name.removesuffix(".log") + ".usage.json")


def _read(path: Path) -> dict[str, Any]:
    nothing: dict[str, Any] = {"agents": {}, "read": 0, "cached": 0, "limit": None}
    try:
        return {**nothing, **json.loads(path.read_text(encoding="utf-8"))}
    except (OSError, ValueError, TypeError):
        return nothing


def _change(log: RunLog, change: Callable[[dict[str, Any]], None]) -> None:
    path = usage_file(log.path)
    with _write_lock:
        now = _read(path)
        change(now)
        unfinished = path.with_name(path.name + ".tmp")
        for wait in (0.05, 0.2, 0):  # Windows won't replace a file while the panel reads it
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                unfinished.write_text(json.dumps(now), encoding="utf-8")
                unfinished.replace(path)
                return
            except OSError as error:
                problem = error
            time.sleep(wait)
    _warnings.warning("could not write %s: %s", path, problem)
