"""What counts as a usable answer from a reviewer. No Git: the code is a table of files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from samples.cli.bounded_team import verdict
from samples.cli.bounded_team.agent import BadAnswer
from samples.cli.bounded_team.verdict import (
    Answer, check_enforcer, check_review, confirmer_prompt, enforcer_prompt, reviewer_prompt,
)

TREE = "the reviewed code"
LINES = {"src/cli.py": 3, "empty.py": 0}

PASS: dict[str, Any] = {"verdict": "PASS", "findings": [], "notes": []}
FINDING = {"where": "src/cli.py line 1", "problem": "It should be 3", "earlier": 0}
REJECT: dict[str, Any] = {"verdict": "REJECT", "findings": [FINDING], "notes": []}
MET = {"id": 1, "met": True, "file": "src/cli.py", "line": 1, "why": "x is set here"}
NOT_MET = {"id": 2, "met": False, "file": "", "line": 0, "why": "Nothing does it"}


@pytest.fixture(autouse=True)
def code(monkeypatch: pytest.MonkeyPatch) -> None:
    def line_count(work: Path, tree: str, path: str) -> int | None:
        return LINES.get(path) if tree == TREE else None

    monkeypatch.setattr(verdict, "line_count", line_count)


def enforce(answer: dict[str, Any], *requirements: Any, wanted: tuple[int, ...] = (1,)) -> Answer:
    return check_enforcer({**answer, "requirements": list(requirements)}, list(wanted),
                          Path("work"), TREE, 0)


def test_a_clean_pass_is_taken_with_its_notes() -> None:
    assert check_review({**PASS, "notes": ["A  long\nname"]}, 0) == (
        Answer("PASS", [], ["A long name"], False))


@pytest.mark.parametrize("said", ["REJECT", "SPECIFICATION_CONFLICT"])
def test_a_rejection_says_where_and_what(said: str) -> None:
    assert check_review({**REJECT, "verdict": said}, 0) == (
        Answer(said, ["src/cli.py line 1: It should be 3"], [], False))


@pytest.mark.parametrize(("bad", "why"), [
    ({**PASS, "findings": [FINDING]}, "says PASS but lists findings"),
    ({**REJECT, "findings": []}, "says REJECT but gives no findings"),
    ({**REJECT, "verdict": "SPECIFICATION_CONFLICT", "findings": []}, "gives no findings"),
    ({**PASS, "verdict": "pass"}, "'pass' is not a verdict"),
    ({**PASS, "verdict": None}, "None is not a verdict"),
    ({"verdict": "PASS", "findings": []}, "missing or the wrong shape"),
    ({**REJECT, "findings": ["It is wrong"]}, "missing or the wrong shape"),
    ({**REJECT, "findings": [{**FINDING, "problem": 3}]}, "missing or the wrong shape"),
    ({**REJECT, "findings": [{**FINDING, "problem": " "}]}, "blank entry"),
    ({**PASS, "notes": "none"}, "notes is not a list"),
])
def test_a_review_that_contradicts_itself_or_has_holes_is_refused(
    bad: dict[str, Any], why: str,
) -> None:
    with pytest.raises(BadAnswer, match=why):
        check_review(bad, 0)


@pytest.mark.parametrize(("earlier", "again"), [(0, False), (1, True), (2, True)])
def test_a_finding_can_be_an_earlier_problem_that_is_back(earlier: int, again: bool) -> None:
    answer = {**REJECT, "findings": [FINDING, {**FINDING, "earlier": earlier}]}
    assert check_review(answer, 2).again is again


@pytest.mark.parametrize("earlier", [-1, 3, True, "1", None])
def test_a_finding_cannot_be_an_earlier_problem_that_was_not_shown(earlier: Any) -> None:
    with pytest.raises(BadAnswer, match="no earlier problem"):
        check_review({**REJECT, "findings": [{**FINDING, "earlier": earlier}]}, 2)


def test_a_pass_says_where_every_requirement_is_met() -> None:
    second = {**MET, "id": 2, "file": "src\\cli.py", "line": 3, "why": "So is\ny"}
    assert enforce(PASS, second, MET, wanted=(1, 2)).met == (
        "2. src\\cli.py line 3: So is y", "1. src/cli.py line 1: x is set here")


def test_a_requirement_that_is_not_met_must_be_rejected() -> None:
    with pytest.raises(BadAnswer, match="says PASS but requirement 2 is not met"):
        enforce(PASS, MET, NOT_MET, wanted=(1, 2))
    rejected = enforce(REJECT, MET, NOT_MET, wanted=(1, 2))
    assert rejected.verdict == "REJECT"
    assert rejected.met == ("1. src/cli.py line 1: x is set here",)


@pytest.mark.parametrize("requirements", [
    [], [MET, MET], [{**MET, "id": 2}], [MET, {**MET, "id": 2}], [{**MET, "id": "1"}],
])
def test_every_requirement_is_answered_exactly_once(requirements: list[Any]) -> None:
    with pytest.raises(BadAnswer, match="once each"):
        enforce(PASS, *requirements)


@pytest.mark.parametrize("answer", [PASS, REJECT])
@pytest.mark.parametrize("place", [
    {"file": "src/nope.py"}, {"file": None}, {"file": "empty.py"}, {"line": 0}, {"line": 4},
    {"line": True}, {"line": "1"}, {"line": 1.0},
])
def test_evidence_must_point_to_a_line_that_exists(
    answer: dict[str, Any], place: dict[str, Any],
) -> None:
    with pytest.raises(BadAnswer, match="which does not exist"):
        enforce(answer, {**MET, **place})


def test_evidence_must_be_in_the_code_that_was_reviewed() -> None:
    with pytest.raises(BadAnswer, match="does not exist"):
        check_enforcer({**PASS, "requirements": [MET]}, [1], Path("work"), "other code", 0)


@pytest.mark.parametrize(("requirement", "why"), [
    ({**MET, "met": "yes"}, "neither met nor unmet"), ({**MET, "why": " "}, "blank entry"),
    ({"id": 1, "met": True}, "missing or the wrong shape"), ("met", "missing or the wrong shape"),
])
def test_a_requirement_answered_badly_is_refused(requirement: Any, why: str) -> None:
    with pytest.raises(BadAnswer, match=why):
        enforce(PASS, requirement)


def test_the_enforcers_answer_must_pass_the_same_checks_as_a_review() -> None:
    with pytest.raises(BadAnswer, match="lists findings"):
        enforce({**PASS, "findings": [FINDING]}, MET)


def test_a_reviewer_is_shown_the_earlier_problems_by_number() -> None:
    for prompt in (enforcer_prompt("C", "D", ["a", "b"]), reviewer_prompt("C", "D", ["a", "b"])):
        assert "\n1. a\n2. b\n" in prompt
    assert "Problems found in earlier versions" not in enforcer_prompt("C", "D", [])


def test_only_whoever_checks_the_contract_is_asked_about_each_requirement() -> None:
    asks = "one entry for every requirement"
    assert asks in enforcer_prompt("C", "D", [])
    assert asks not in reviewer_prompt("C", "D", [])
    after_a_fix = confirmer_prompt("C", "D", ["a bug"], ["1. src/cli.py line 1: here"])
    for part in (asks, "1. a bug", "1. src/cli.py line 1: here", "The Enforcer passed"):
        assert part in after_a_fix
