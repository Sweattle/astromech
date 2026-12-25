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

# Who must pass an attempt before it is accepted, in this order. Astromech's
# part is the file list and the tests.
JUDGES = (Speaker.ASTROMECH, Speaker.ENFORCER, Speaker.CODE_REVIEWER)


@dataclass(frozen=True)
class Verdict:
    """What one judge said, and the fingerprint of the code it was about."""

    by: str
    passed: bool
    tree: str
    findings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()  # worth saying, but no reason to reject


@dataclass
class Attempt:
    """One Coder's go at the job."""

    tree: str
    verdicts: list[Verdict] = field(default_factory=list)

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

    def save(self, path: Path) -> None:
        write_whole(path, (json.dumps(asdict(self), indent=2) + "\n").encode("utf-8"))


@dataclass
class Record(RunRecord):
    """A Build run."""

    attempts: list[Attempt] = field(default_factory=list)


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
    return Record(data["contract"], data["retries_used"], [
        Attempt(attempt["tree"], [
            Verdict(v["by"], v["passed"], v["tree"], tuple(v["findings"]),
                    tuple(v["notes"]))
            for v in attempt["verdicts"]])
        for attempt in data["attempts"]])
