"""What one Build run or Release run has done so far.

Each run's record is one small JSON file in the state folder, which the agents can't reach.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .contract import write_whole
from .runlog import Speaker

# Who must pass the same code before it is accepted, in this order. Astromech's
# part is the file list.
JUDGES = (Speaker.ASTROMECH, Speaker.CODE_REVIEWER, Speaker.ENFORCER)


@dataclass(frozen=True)
class Verdict:
    """What one judge said, and the fingerprint of the code it was about."""

    by: str
    passed: bool
    tree: str
    findings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()  # worth saying, but no reason to reject
    again: bool = False  # a problem that was already found is still there, or back


@dataclass
class Attempt:
    """One round: a Coder's go at the job, and what the judges said."""

    tree: str
    verdicts: list[Verdict] = field(default_factory=list)
    round: int = 1  # rounds can be passed over, so this isn't its place in the list

    @property
    def rejection(self) -> Verdict | None:
        return next((v for v in self.verdicts if not v.passed), None)

    @property
    def accepted(self) -> bool:
        """Every judge passed exactly this code, and nobody rejected it."""
        passed = {v.by for v in self.verdicts if v.passed and v.tree == self.tree}
        return self.rejection is None and passed == {judge.value for judge in JUDGES}

    def judged_by(self, judge: Speaker) -> bool:
        return any(v.by == judge.value for v in self.verdicts)


@dataclass
class RunRecord:
    """What every record holds."""

    contract: str  # the contract's fingerprint
    retries_used: int = 0  # over the whole job, not for each question
    dollars: float = 0  # what the calls cost at list price, as far as they said

    def save(self, path: Path) -> None:
        write_whole(path, (json.dumps(asdict(self), indent=2) + "\n").encode("utf-8"))


@dataclass
class Record(RunRecord):
    """A Build run."""

    attempts: list[Attempt] = field(default_factory=list)
    # What had been spent when the owner said yes to more rounds.
    more_from: float | None = None


@dataclass
class ReleaseRecord(RunRecord):
    """A Release run. Each stage fills in its part; blank means not done yet."""

    tree: str = ""  # the code Build accepted
    checklist: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)  # the Release Manager's answer
    commit: str = ""
    text: str = ""  # the fingerprint of the pull request's text
    url: str = ""  # the pull request


def load_release(path: Path) -> ReleaseRecord:
    return ReleaseRecord(**json.loads(path.read_bytes()))


def load_record(path: Path) -> Record:
    data = json.loads(path.read_bytes())
    return Record(data["contract"], data["retries_used"], data.get("dollars", 0), [
        Attempt(attempt["tree"], [
            Verdict(v["by"], v["passed"], v["tree"], tuple(v["findings"]),
                    tuple(v["notes"]), v.get("again", False))
            for v in attempt["verdicts"]], attempt.get("round", number))
        for number, attempt in enumerate(data["attempts"], start=1)], data.get("more_from"))
