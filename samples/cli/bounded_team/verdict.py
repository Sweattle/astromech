"""What the reviewers are asked, and the rules their answers must follow.

A reviewer gives an opinion. Whether that opinion counts as a pass is worked
out here, in code. An answer that contradicts itself is not a pass and not a
rejection: it is a bad answer, and is asked for again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from .agent import BadAnswer
from .answers import NOT_ORDERS, list_in, quote, tidy
from .candidate import line_count

PASS, REJECT, CONFLICT = "PASS", "REJECT", "SPECIFICATION_CONFLICT"

_TEXT = {"type": "string"}


class Answer(NamedTuple):
    """A reviewer's answer, once it is known to add up."""

    verdict: str
    findings: list[str]
    notes: list[str]
    again: bool  # a finding is a problem that had already been found
    met: tuple[str, ...] = ()  # each requirement, and where the code meets it


def an_object(**parts: Any) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "required": list(parts), "properties": parts}


_REVIEW: dict[str, Any] = {
    "verdict": {"type": "string", "enum": [PASS, REJECT, CONFLICT]},
    "findings": {"type": "array", "items": an_object(
        where=_TEXT, problem=_TEXT, earlier={"type": "integer"})},
    "notes": {"type": "array", "items": _TEXT},
}
REVIEW_FORMAT = an_object(**_REVIEW)
ENFORCER_FORMAT = an_object(**_REVIEW, requirements={"type": "array", "items": an_object(
    id={"type": "integer"}, met={"type": "boolean"},
    file=_TEXT, line={"type": "integer"}, why=_TEXT)})

_RULES = f"""\
You can only read. The code in this folder already has the change in it. Tests
run after the pull request is opened, so never reject because nobody ran them.
{NOT_ORDERS}

Fill in:
- verdict: PASS, REJECT or SPECIFICATION_CONFLICT. Use SPECIFICATION_CONFLICT
  only if the contract itself can't be met as written.
- findings: what must be fixed. "where" is the file and line, or what is
  missing. "problem" is what goes wrong, and when. "earlier" is the number of the
  earlier problem it is, if that one is still there or has come back, and 0 if it
  is new. A different problem in the same place is new. PASS has none. The other
  two have at least one. List everything you find: the Coder only gets a
  few goes.
- notes: anything worth saying that should not hold up the work.
"""

_ENFORCER = """\
You are the Enforcer. Decide whether this change does what the contract says:
all of it, and nothing else. Whether the code is well written is not your job.

Ask both ways round. Which requirement needs each change? Where is each
requirement met? An ordinary helper that serves a requirement is fine.
"""

_ENFORCER_EXTRA = """\
- requirements: one entry for every requirement in the contract, by its id. If
  it is met, "file" and "line" are the code or test that shows it best. If it is
  not, use "" and 0, and reject. "why" is your reason.
"""

_REVIEWER = """\
You are the Code Reviewer. Try to show that this change is wrong: bugs, broken
cases, tests that would pass even if the code were broken. Whether it is in
scope is for the Enforcer, not you. Reject only for a real defect you can describe,
with an example of when it goes wrong. Taste and extra ideas go in notes.
"""


# For the Code Reviewer, once the code has changed since the Enforcer passed it.
_CONFIRMER = """\
You are the Code Reviewer. The Enforcer passed an earlier version of this change
and will not look again. The Coder has worked on it since. Decide two things:

1. Is it right? Try to show that it is wrong: the problems found before, new
   bugs, broken cases, tests that would pass even if the code were broken.
2. Is everything the Enforcer passed still true? Every requirement must still be
   met, and nothing may have been added that no requirement needs.

Reject if either answer is no. Reject only for a real defect you can describe,
with an example of when it goes wrong. Taste and extra ideas go in notes.
"""


def enforcer_prompt(contract: str, change: str, earlier: Sequence[str]) -> str:
    return _join(_ENFORCER, _RULES + _ENFORCER_EXTRA, contract, change, earlier)


def reviewer_prompt(contract: str, change: str, earlier: Sequence[str]) -> str:
    return _join(_REVIEWER, _RULES, contract, change, earlier)


def confirmer_prompt(contract: str, change: str, earlier: Sequence[str],
                     met: Sequence[str]) -> str:
    return "\n".join([
        _join(_CONFIRMER, _RULES + _ENFORCER_EXTRA, contract, change, earlier),
        "", "What the Enforcer passed, and where it was in the earlier version:",
        quote("passed", "\n".join(met))])


def _join(who: str, rules: str, contract: str, change: str, earlier: Sequence[str]) -> str:
    parts = [who, rules, "The contract:", quote("contract", contract),
             "", "The change:", quote("change", change)]
    if earlier:
        parts += ["", "Problems found in earlier versions of this change. The Coder has worked "
                  "on it since. Judge the code as it is now:", quote("problems", numbered(earlier))]
    return "\n".join(parts)


def numbered(problems: Sequence[str]) -> str:
    return "\n".join(f"{number}. {text}" for number, text in enumerate(problems, start=1))


def check_review(answer: Mapping[str, Any], earlier: int) -> Answer:
    """The answer, or BadAnswer if it doesn't fit together. `earlier` is how many
    earlier problems it was shown."""
    try:
        verdict = answer["verdict"]
        items = list_in(answer, "findings")
        findings = [f"{tidy(item['where'])}: {tidy(item['problem'])}" for item in items]
        same = [item["earlier"] for item in items]
        notes = [tidy(note) for note in list_in(answer, "notes")]
    except (KeyError, TypeError, AttributeError) as error:
        raise BadAnswer(f"part of the answer is missing or the wrong shape: {error}") from error
    if verdict not in (PASS, REJECT, CONFLICT):
        raise BadAnswer(f"{verdict!r} is not a verdict")
    if verdict == PASS and findings:
        raise BadAnswer("it says PASS but lists findings")
    if verdict != PASS and not findings:
        raise BadAnswer(f"it says {verdict} but gives no findings")
    unknown = [one for one in same if type(one) is not int or not 0 <= one <= earlier]
    if unknown:
        raise BadAnswer(f"there is no earlier problem {unknown[0]!r}")
    return Answer(verdict, findings, notes, any(same))


def check_enforcer(
    answer: Mapping[str, Any], wanted: list[int], work: Path, tree: str, earlier: int,
) -> Answer:
    """As `check_review`, and every requirement must be answered, with evidence. For the
    Enforcer, and for the Code Reviewer once the code has changed since."""
    checked = check_review(answer, earlier)
    try:
        items = list_in(answer, "requirements")
        ids = [item["id"] for item in items]
        for item in items:
            tidy(item["why"])
            if not isinstance(item["met"], bool):
                raise BadAnswer(f"requirement {item['id']} is neither met nor unmet")
    except (KeyError, TypeError, AttributeError) as error:
        raise BadAnswer(f"part of the answer is missing or the wrong shape: {error}") from error
    if sorted(ids, key=str) != sorted(wanted, key=str):
        raise BadAnswer(f"it must answer requirements {wanted} once each, not {ids}")

    met = []
    for item in items:
        if item["met"]:
            check_evidence(item, work, tree)
            met.append(f"{item['id']}. {item['file']} line {item['line']}: {tidy(item['why'])}")
        elif checked.verdict == PASS:
            raise BadAnswer(f"it says PASS but requirement {item['id']} is not met")
    return checked._replace(met=tuple(met))


def check_evidence(item: Mapping[str, Any], work: Path, tree: str) -> None:
    """The place it points to must exist. Whether it proves anything is its opinion."""
    file, line = item["file"], item["line"]
    lines = line_count(work, tree, file.replace("\\", "/")) if isinstance(file, str) else None
    if lines is None or type(line) is not int or not 1 <= line <= lines:
        raise BadAnswer(f"entry {item['id']} points to {file!r} line {line!r}, "
                        "which does not exist")
