"""What the Release Manager is asked, and the rules its answers must follow.

The Enforcer checks the change against the list of requirements. The Release
Manager asks whether that list was everything you were promised. So it is asked
twice, by separate calls:

1. Your words, the contract and the finished code. What must be true before this
   goes out? It isn't shown any earlier verdict, so it can't just agree with one.
2. The same again, with that checklist, the change and the earlier reviews. Is
   each item true, and what could not be checked?
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .agent import BadAnswer
from .answers import NOT_ORDERS, list_in, quote, tidy
from .verdict import an_object, check_evidence

RELEASE, HOLD = "RELEASE", "HOLD"
_LONGEST_TITLE = 70

_TEXT = {"type": "string"}
_TEXTS = {"type": "array", "items": _TEXT}
CHECKLIST_FORMAT = an_object(items={"type": "array", "items": an_object(
    what=_TEXT, requirement={"type": "integer"})})
RELEASE_FORMAT = an_object(
    verdict={"type": "string", "enum": [RELEASE, HOLD]},
    title=_TEXT,
    items={"type": "array", "items": an_object(
        id={"type": "integer"}, met={"type": "boolean"},
        file=_TEXT, line={"type": "integer"}, why=_TEXT)},
    problems=_TEXTS,
    not_checked={"type": "array", "items": an_object(
        what=_TEXT, matters={"type": "boolean"})},
    notes=_TEXTS)

_WHO = f"""\
You are the Release Manager. The owner was promised something. Decide whether
all of it is really there and fit to go out. You can only read. The finished
code is in this folder. You can't add to the job, change the contract, or merge.
{NOT_ORDERS}
"""

_CHECKLIST = """\
Write the checklist for this release, before you judge anything. Start from the
owner's own words, not from the numbered requirements: those were worked out
from the owner's words, and something may have been missed.

Think about what the owner would see, each requirement, parts that must work
together, the documents and tests that should come with it, and what had to be
left alone. Don't add ideas of your own. At most {most} items.

Fill in:
- items: "what" is one thing that must be true. "requirement" is the id of the
  requirement it comes from, or 0 if it is in the owner's words but in none of
  them. Every requirement needs at least one item.
"""

_VERDICT = f"""\
Go through the checklist against the finished code, not only the lines that
changed. The earlier reviews are claims for you to question, not proof. Tests
run after the pull request is opened. That nobody has run them yet is no reason
to HOLD.

Fill in:
- verdict: RELEASE only if every item is met, there are no problems, and nothing
  that matters is left unchecked. Otherwise HOLD.
- title: a title for the pull request, at most {_LONGEST_TITLE} characters.
- items: one entry for every checklist item, by its id. If it is met, "file" and
  "line" are the place that shows it best. If not, use "" and 0. "why" is your
  reason.
- problems: anything else that must stop the release.
- not_checked: what you could not check, such as something that needs a real
  server. "matters" is true if the job can't be called done without it.
- notes: anything worth saying that should not hold it up.
"""


def _most_items(requirements: int) -> int:
    """How long a checklist may be. Every requirement needs an item, so a big job
    has room for a long one."""
    return max(30, 2 * requirements)


def checklist_prompt(contract: str, requirements: int) -> str:
    ask = _CHECKLIST.format(most=_most_items(requirements))
    return "\n".join([_WHO, ask, "The contract, with the owner's words as \"job\":",
                      quote("contract", contract)])


def verdict_prompt(contract: str, checklist: str, change: str, reviews: str) -> str:
    return "\n".join([
        _WHO, _VERDICT, "The contract, with the owner's words as \"job\":",
        quote("contract", contract), "", "The checklist:", quote("checklist", checklist),
        "", "The change:", quote("change", change),
        "", "The earlier reviews:",
        quote("reviews", reviews)])


def check_checklist(answer: Mapping[str, Any], wanted: Sequence[int]) -> list[dict[str, Any]]:
    """The checklist, numbered, or BadAnswer if it leaves a requirement out."""
    try:
        items = [{"id": number, "what": tidy(item["what"]), "requirement": item["requirement"]}
                 for number, item in enumerate(list_in(answer, "items"), start=1)]
    except (KeyError, TypeError, AttributeError) as error:
        raise BadAnswer(f"part of the answer is missing or the wrong shape: {error}") from error
    most = _most_items(len(wanted))
    if len(items) > most:
        raise BadAnswer(f"it has more than {most} items")
    named = [item["requirement"] for item in items]
    unknown = [number for number in named if number not in (0, *wanted)]
    if unknown:
        raise BadAnswer(f"there is no requirement {unknown[0]}")
    missing = [number for number in wanted if number not in named]
    if missing:
        raise BadAnswer(f"nothing on it covers requirement {missing[0]}")
    return items


def check_verdict(
    answer: Mapping[str, Any], checklist: Sequence[Mapping[str, Any]], work: Path, tree: str,
) -> dict[str, Any]:
    """A tidy copy of the answer, or BadAnswer if it doesn't add up."""
    try:
        result: dict[str, Any] = {
            "verdict": answer["verdict"],
            "title": _title(answer["title"]),
            "items": [{"id": item["id"], "met": item["met"], "file": item["file"],
                       "line": item["line"], "why": tidy(item["why"])}
                      for item in list_in(answer, "items")],
            "problems": [tidy(problem) for problem in list_in(answer, "problems")],
            "not_checked": [{"what": tidy(item["what"]), "matters": item["matters"]}
                            for item in list_in(answer, "not_checked")],
            "notes": [tidy(note) for note in list_in(answer, "notes")],
        }
    except (KeyError, TypeError, AttributeError) as error:
        raise BadAnswer(f"part of the answer is missing or the wrong shape: {error}") from error

    if result["verdict"] not in (RELEASE, HOLD):
        raise BadAnswer(f"{result['verdict']!r} is not a verdict")
    wanted, ids = [item["id"] for item in checklist], [item["id"] for item in result["items"]]
    if sorted(ids, key=str) != sorted(wanted, key=str):
        raise BadAnswer(f"it must answer items {wanted} once each, not {ids}")
    for item in (*result["items"], *result["not_checked"]):
        if not isinstance(item.get("met", item.get("matters")), bool):
            raise BadAnswer("each item must say true or false")
    for item in result["items"]:
        if item["met"]:
            check_evidence(item, work, tree)

    against = reasons(result, checklist)
    if result["verdict"] == RELEASE and against:
        raise BadAnswer(f"it says RELEASE, but also: {against[0]}")
    if result["verdict"] == HOLD and not against:
        raise BadAnswer("it says HOLD but gives no reason")
    return result


def _title(text: str) -> str:
    """The title, made fit for a pull request. The owner reads it before it is sent,
    so a poor one isn't worth asking for the whole verdict again."""
    # A pull request page acts on these: @ tells a person, # links or closes an issue, and
    # some words in brackets switch the checks off.
    title = tidy(re.sub(r"[@#\[\]]", "", text))
    if len(title) <= _LONGEST_TITLE:
        return title
    whole_words = title[:_LONGEST_TITLE + 1].rpartition(" ")[0]
    return whole_words.rstrip(" ,;:-") or title[:_LONGEST_TITLE]


def reasons(result: Mapping[str, Any], checklist: Sequence[Mapping[str, Any]]) -> list[str]:
    """Everything in the answer that must stop the release."""
    what = {item["id"]: item["what"] for item in checklist}
    return [
        *(f"Not met: {what[item['id']]} ({item['why']})"
          for item in result["items"] if not item["met"]),
        *result["problems"],
        *(f"Could not be checked: {item['what']}"
          for item in result["not_checked"] if item["matters"]),
    ]
