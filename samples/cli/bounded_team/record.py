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

# Who judges the code, in this order. Astromech's part is the file list. The Enforcer is
# finished once it passes: after that, the Code Reviewer checks that fixes keep what it passed.
JUDGES = (Speaker.ASTROMECH, Speaker.ENFORCER, Speaker.CODE_REVIEWER)


@dataclass(frozen=True)
class Verdict:
    """What one judge said, and the fingerprint of the code it was about."""

    by: str
    passed: bool
    tree: str
    findings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()  # worth saying, but no reason to reject
    again: bool = False  # a problem that was already found is still there, or back
    met: tuple[str, ...] = ()  # each requirement, and where the code meets it


@dataclass
class Attempt:
    """A Coder's go at the job, and what the judges said."""

    tree: str
    verdicts: list[Verdict] = field(default_factory=list)
    number: int = 1  # its stages' number. Some can be passed over, so not its place in the list

    @property
    def rejection(self) -> Verdict | None:
        return next((v for v in self.verdicts if not v.passed), None)

    def passed(self, judge: Speaker) -> Verdict | None:
        """The judge's pass of exactly this code."""
        return next((v for v in self.verdicts
                     if v.passed and v.by == judge.value and v.tree == self.tree), None)

    def judged_by(self, judge: Speaker) -> bool:
        return any(v.by == judge.value for v in self.verdicts)


@dataclass
class RunRecord:
    """What every record holds."""

    contract: str  # the contract's fingerprint
    retries_used: int = 0  # over the whole job, not for each question
    dollars: float = 0  # what the calls cost at list price, as far as they said
    tokens: int = 0  # what Codex used instead, as it doesn't say what it costs

    def save(self, path: Path) -> None:
        write_whole(path, (json.dumps(asdict(self), indent=2) + "\n").encode("utf-8"))


@dataclass
class Record(RunRecord):
    """A Build run."""

    attempts: list[Attempt] = field(default_factory=list)
    # Set when the owner says yes to Round 2: how many attempts there had been, and
    # what had been spent.
    round_two: int | None = None
    round_two_from: float = 0
    round_two_from_tokens: int = 0

    @property
    def enforced(self) -> Verdict | None:
        """The Enforcer's pass. Once it has passed the code, it isn't asked again."""
        return next((passed for attempt in self.attempts
                     if (passed := attempt.passed(Speaker.ENFORCER))), None)

    @property
    def accepted(self) -> bool:
        """The last code was passed by every judge that had to look at it."""
        if not self.attempts or self.attempts[-1].rejection:
            return False
        last, enforced = self.attempts[-1], self.enforced
        reviewed = last.passed(Speaker.CODE_REVIEWER)
        if enforced is None or reviewed is None or not last.passed(Speaker.ASTROMECH):
            return False
        # If the code changed since the Enforcer's pass, the Code Reviewer must have
        # said where the new code meets each requirement.
        return enforced.tree == last.tree or bool(reviewed.met)

    @property
    def strikes(self) -> list[Verdict]:
        """This round's strikes: every rejection that wasn't that judge's first look."""
        looked: set[str] = set()
        found: list[Verdict] = []
        for place, attempt in enumerate(self.attempts):
            for verdict in attempt.verdicts:
                # A free first look in Round 1 isn't given again in Round 2.
                if (not verdict.passed and verdict.by in looked
                        and place >= (self.round_two or 0)):
                    found.append(verdict)
                looked.add(verdict.by)
        return found

    def stuck(self, strikes: int, dollars: float | None,
              tokens: int | None = None) -> str | None:
        """Why this round can't go on, or None if it can."""
        if not self.attempts or not self.attempts[-1].rejection:
            return None
        struck = self.strikes
        if len(struck) >= strikes:
            why = ("the same problem keeps coming back" if any(v.again for v in struck)
                   else "each fix brings a new problem")
            return f"{len(struck)} strikes: {why}"
        spent = self.dollars - self.round_two_from
        if dollars is not None and spent >= dollars:
            return f"it has spent ${spent:.2f} at list price"
        used = self.tokens - self.round_two_from_tokens
        return f"it has used {used:,} tokens" if tokens is not None and used >= tokens else None

    def still_wrong(self) -> list[Verdict]:
        """What must be put right: each judge's latest verdict, if it was a rejection."""
        latest: dict[str, Verdict] = {}
        for attempt in self.attempts:
            # Astromech looks every time, so what it said before is out of date.
            latest.pop(Speaker.ASTROMECH.value, None)
            latest |= {verdict.by: verdict for verdict in attempt.verdicts}
        return [verdict for verdict in latest.values() if not verdict.passed]

    def problems(self) -> list[str]:
        """Everything the reviewers have found so far, oldest first, each once."""
        return list(dict.fromkeys(
            finding for attempt in self.attempts for verdict in attempt.verdicts
            if verdict.by != Speaker.ASTROMECH.value for finding in verdict.findings))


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
    return Record(data["contract"], data["retries_used"], data.get("dollars", 0),
                  data.get("tokens", 0), [
        Attempt(attempt["tree"], [
            Verdict(v["by"], v["passed"], v["tree"], tuple(v["findings"]), tuple(v["notes"]),
                    v.get("again", False), tuple(v.get("met", ())))
            for v in attempt["verdicts"]], attempt.get("number", number))
        for number, attempt in enumerate(data["attempts"], start=1)],
        data.get("round_two"), data.get("round_two_from", 0),
        data.get("round_two_from_tokens", 0))
