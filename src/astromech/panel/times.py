"""How long a run and its stages took, worked out from the run's audit trail.

A run can stop and carry on later, so its time is the time something was really
running. Waiting for a yes doesn't count.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from ..audit import StoredAuditRecord
from ..runner import _LATE, NOTHING_TO_DO

PAST_RUNS = 3  # how many earlier runs a stage is compared with
LOOK_BACK = 10  # how many runs to look through for them


@dataclass
class Times:
    """`stages` has each finished stage's seconds. `since` and `stage_since` say
    when the run and its current stage started, if the run is going now."""

    worked: float = 0.0
    stages: dict[str, float] = field(default_factory=dict)
    since: datetime | None = None
    stage_since: datetime | None = None


def read_times(trail: Sequence[StoredAuditRecord], *, going: bool) -> Times:
    """`going` says if something is working on the run now. If not, a stretch
    with no end is one that was cut off, and it ends at its last record."""
    times = Times()
    started: datetime | None = None  # this stretch of work
    last = stage_began = datetime.min
    waited: set[str] = set()  # stages that took more than one stretch
    for row in trail:
        action, stage = str(row.payload.get("action")), row.payload.get("stage")
        try:
            at = datetime.fromisoformat(str(row.payload.get("emitted_at")))
        except ValueError:  # a damaged record; `astromech audit` reports it
            continue
        if action == "run-started":
            if started is not None:  # the one before was cut off
                times.worked += (last - started).total_seconds()
            started = last = stage_began = at
        elif started is None or not action.startswith(("run-", "stage-")):
            continue  # an approval, say, which is not work
        elif action.startswith("run-"):
            times.worked += (at - started).total_seconds()
            started = None
        elif action != "stage-reopened":
            last = at
            if action == "stage-intent-recorded":
                continue  # the same stage goes on
            if action == "stage-still-running":
                waited.add(str(stage))
            after = str(row.payload.get("after_state"))
            told = _LATE not in after and not after.endswith(NOTHING_TO_DO)
            if action == "stage-completed" and stage not in waited and told:
                times.stages[str(stage)] = (at - stage_began).total_seconds()
            stage_began = at
    if started is not None:
        if going:
            times.since, times.stage_since = started, stage_began
        else:
            times.worked += (last - started).total_seconds()
    return times


def past_times(newest_first: Sequence[Times]) -> dict[str, list[float]]:
    """Each stage's seconds in the last few runs that finished it, oldest first."""
    past: dict[str, list[float]] = {}
    for times in newest_first:
        for stage, seconds in times.stages.items():
            if len(past.setdefault(stage, [])) < PAST_RUNS:
                past[stage].insert(0, seconds)
    return past
