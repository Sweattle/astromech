"""Puts what a run's command printed in among the lines of the runbook's own log.

A printed line doesn't say when it was printed. But the command says as each stage starts
and ends, and the run's audit trail has the time of both. So a line is put after the last
of those before it.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime

from ..audit import StoredAuditRecord
from ..scomp.reader import LogLine

_MARK = re.compile(r"Stage \d+ of \d+: (\S+) (started|done|failed|stopped|is waiting)\b")
_ENDED = ("stage-failed", "stage-indeterminate", "stage-error", "stage-still-running",
          "stage-pre-issuance-failure")
_RECORDS = {
    "started": ("stage-intent-recorded",), "done": ("stage-completed",), "failed": _ENDED,
    "stopped": _ENDED, "is waiting": ("stage-waiting-for-approval",)}


def in_order(
    printed: Sequence[LogLine], own: Sequence[LogLine], trail: Sequence[StoredAuditRecord],
    show: Callable[[LogLine], bool],
) -> list[LogLine]:
    """Both logs from their start, as one. `show` says which printed lines to keep: the ones
    left out still say where the others go."""
    kept = ((at, line) for at, line in _printed_at(printed, trail) if show(line))
    # A line that was printed as a stage ended comes after what the stage itself wrote.
    return [line for _, line in heapq.merge(_own_at(own), kept, key=lambda pair: pair[0])]


def _printed_at(
    lines: Sequence[LogLine], trail: Sequence[StoredAuditRecord],
) -> Iterator[tuple[datetime, LogLine]]:
    now, seen = datetime.min, 0
    for line in lines:
        if mark := _MARK.match(line.text):
            for number in range(seen, len(trail)):
                row = trail[number].payload
                if row.get("stage") == mark[1] and row.get("action") in _RECORDS[mark[2]]:
                    now, seen = max(now, _here(str(row.get("emitted_at")), now)), number + 1
                    break
        yield now, line


def _own_at(lines: Sequence[LogLine]) -> Iterator[tuple[datetime, LogLine]]:
    now = datetime.min
    for line in lines:
        try:
            at = datetime.strptime(f"{line.date} {line.time[:8]}", "%m-%d-%Y %H:%M:%S")
        except ValueError:  # not in the log's layout, so it stays by the one before
            at = now
        now = max(now, at)
        yield now, line


def _here(text: str, otherwise: datetime) -> datetime:
    """A moment by this computer's clock, to the second, as the runbook's log has it."""
    try:
        return datetime.fromisoformat(text).astimezone().replace(tzinfo=None, microsecond=0)
    except (ValueError, OSError, OverflowError):  # a damaged record; `astromech audit` reports it
        return otherwise
