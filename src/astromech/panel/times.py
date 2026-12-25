"""How long a run took, worked out from the run's audit trail.

A run can stop and carry on later, so its time is the time something was really
running. Waiting for a yes doesn't count.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from ..audit import StoredAuditRecord


@dataclass
class Times:
    """`since` says when the run started, if it is going now."""

    worked: float = 0.0
    since: datetime | None = None


def read_times(trail: Sequence[StoredAuditRecord], *, going: bool) -> Times:
    """`going` says if something is working on the run now. If not, a stretch
    with no end is one that was cut off, and it ends at its last record."""
    times = Times()
    started: datetime | None = None  # this stretch of work
    last = datetime.min
    for row in trail:
        action = str(row.payload.get("action"))
        try:
            at = datetime.fromisoformat(str(row.payload.get("emitted_at")))
        except ValueError:  # a damaged record; `astromech audit` reports it
            continue
        if action == "run-started":
            if started is not None:  # the one before was cut off
                times.worked += (last - started).total_seconds()
            started = last = at
        elif started is None or not action.startswith(("run-", "stage-")):
            continue  # an approval, say, which is not work
        elif action.startswith("run-"):
            times.worked += (at - started).total_seconds()
            started = None
        elif action != "stage-reopened":
            last = at
    if started is not None:
        if going:
            times.since = started
        else:
            times.worked += (last - started).total_seconds()
    return times
