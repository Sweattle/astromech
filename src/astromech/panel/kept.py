"""Answers that are slow to get, such as what an AI's own tool says, kept for a while."""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

_KEEP_SECONDS = 60  # an answer is used again for this long


class Kept:
    """Asks each question at most once a minute, however often the page does."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # guards the two below
        self._locks: dict[str, threading.Lock] = {}
        self._known: dict[str, tuple[float, Sequence[Any]]] = {}

    def of(self, name: str, find_out: Callable[[], Sequence[Any]]) -> Sequence[Any]:
        """An empty list means nobody knows."""
        with self._lock:
            lock = self._locks.setdefault(name, threading.Lock())
        with lock:
            asked, answer = self._known.get(name, (None, ()))
            if asked is None or time.monotonic() - asked > _KEEP_SECONDS:
                try:
                    answer = find_out()
                except (OSError, ValueError, LookupError, TypeError, AttributeError,
                        subprocess.SubprocessError):
                    answer = []
                self._known[name] = time.monotonic(), answer
            return answer
