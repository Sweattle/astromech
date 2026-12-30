"""Whether each droid can be used on this computer, by the runbook's own checks.

The panel knows nothing about how a tool is installed or signed in: a runbook hands it a
`check` with each choice. Only a sure no counts. A check that fails, or takes too long,
says nothing, so it never holds a run back.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

Check = Callable[[], str]

_KEEP_SECONDS = 60  # a good answer is used again for this long
_WAIT_SECONDS = 30  # after this, a check has no answer


@dataclass
class _Known:
    since: float  # when it was last asked, or answered
    going: bool = True
    problem: str = ""
    again: bool = False  # someone asked while it was going
    stale: bool = False  # what it asks about changed while it was going


class Checks:
    """Runs each check on a thread of its own, one at a time, and remembers the answer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._known: dict[Check, _Known] = {}

    def of(self, checks: Mapping[str, Check], ask: bool) -> dict[str, Any]:
        """What is known now, without waiting: each value's problem, if it has one, and
        whether there is more to come. `ask` starts the checks that are due."""
        with self._lock:
            for check in dict.fromkeys(checks.values()) if ask else ():
                known_now = self._known.get(check)
                if known_now is not None and known_now.going:
                    known_now.again = True
                elif self._due(known_now):
                    self._start(check)
            known = {value: self._known[check] for value, check in checks.items()
                     if check in self._known}
            now = time.monotonic()
            late = {value for value, one in known.items()
                    if one.going and now - one.since > _WAIT_SECONDS}
            return {
                # While it is asked again, the last answer stands.
                "problems": {value: one.problem for value, one in known.items()
                             if one.problem and value not in late},
                "asking": any(one.going for value, one in known.items() if value not in late),
            }

    def forget(self, checks: Iterable[Check]) -> None:
        """Ask these again the next time, however good the last answer was. One that is on
        its way is asked again once it has come."""
        with self._lock:
            for check in checks:
                known = self._known.get(check)
                if known is not None and known.going:
                    known.stale = True
                else:
                    self._known.pop(check, None)

    @staticmethod
    def _due(known: _Known | None) -> bool:
        if known is None:
            return True
        # A problem is always looked at again: it may have just been put right.
        return bool(known.problem) or time.monotonic() - known.since > _KEEP_SECONDS

    def _start(self, check: Check) -> None:
        before = self._known.get(check)
        self._known[check] = _Known(time.monotonic(), problem=before.problem if before else "")
        # Not waited for when the panel closes.
        threading.Thread(target=self._run, args=(check,), daemon=True).start()

    def _run(self, check: Check) -> None:
        problem = ""
        try:
            said = check()
            problem = said if isinstance(said, str) else ""
        except Exception:  # noqa: BLE001 - it couldn't tell, whatever went wrong
            pass
        finally:
            with self._lock:
                was = self._known[check]
                self._known[check] = _Known(time.monotonic(), going=False, problem=problem)
                if was.stale or (problem and was.again):  # it may be right since this one began
                    self._start(check)
