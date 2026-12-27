"""What counts as a usable answer from the Release Manager. No Git."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from samples.cli.bounded_team import verdict
from samples.cli.bounded_team.agent import BadAnswer
from samples.cli.bounded_team.manager import (
    check_checklist, check_verdict, checklist_prompt, reasons, verdict_prompt,
)

TREE = "the accepted code"
ITEMS = [{"what": "x is 2", "requirement": 1}, {"what": "The owner is told", "requirement": 0}]
CHECKLIST = [{"id": number, **item} for number, item in enumerate(ITEMS, start=1)]
MET = [{"id": number, "met": True, "file": "src/cli.py", "line": 1, "why": "Set here"}
       for number in (1, 2)]
NOT_MET = {"id": 2, "met": False, "file": "", "line": 0, "why": "Nothing tells them"}
READY: dict[str, Any] = {
    "verdict": "RELEASE", "title": "Set x to 2", "items": MET, "problems": [],
    "not_checked": [{"what": "A real server", "matters": False}], "notes": ["Nice"]}


@pytest.fixture(autouse=True)
def code(monkeypatch: pytest.MonkeyPatch) -> None:
    """The accepted code is one file of two lines."""
    def line_count(work: Path, tree: str, path: str) -> int | None:
        return 2 if (tree, path) == (TREE, "src/cli.py") else None

    monkeypatch.setattr(verdict, "line_count", line_count)


def judge(**change: Any) -> dict[str, Any]:
    return check_verdict({**READY, **change}, CHECKLIST, Path("work"), TREE)


def test_the_checklist_is_numbered() -> None:
    assert check_checklist({"items": ITEMS}, [1]) == CHECKLIST


@pytest.mark.parametrize(("items", "why"), [
    ([], "nothing on it covers requirement 1"),
    (ITEMS[1:], "nothing on it covers requirement 1"),
    ([*ITEMS, {"what": "x", "requirement": 7}], "there is no requirement 7"),
    ([*ITEMS, {"what": " ", "requirement": 1}], "blank entry"),
    ([{"what": "x"}], "missing or the wrong shape"), ("abc", "not a list"),
    (None, "not a list"),
])
def test_a_checklist_with_holes_is_refused(items: Any, why: str) -> None:
    with pytest.raises(BadAnswer, match=why):
        check_checklist({"items": items}, [1])


@pytest.mark.parametrize(("requirements", "most"), [(1, 30), (15, 30), (16, 32), (40, 80)])
def test_a_big_job_has_room_for_a_long_checklist(requirements: int, most: int) -> None:
    wanted = list(range(1, requirements + 1))
    items = [{"what": "x", "requirement": number} for number in wanted]
    items += [{"what": "x", "requirement": 0}] * (most - requirements)
    assert len(check_checklist({"items": items}, wanted)) == most
    with pytest.raises(BadAnswer, match=f"more than {most} items"):
        check_checklist({"items": [*items, items[0]]}, wanted)
    assert f"At most {most} items" in checklist_prompt("C", requirements)


def test_a_release_with_everything_met_is_taken() -> None:
    assert judge() == READY


@pytest.mark.parametrize(("change", "reason"), [
    ({"items": [MET[0], NOT_MET]}, "Not met: The owner is told (Nothing tells them)"),
    ({"problems": ["The guide is wrong"]}, "The guide is wrong"),
    ({"not_checked": [{"what": "Azure", "matters": True}]}, "Could not be checked: Azure"),
])
def test_anything_that_must_stop_the_release_means_hold(
    change: dict[str, Any], reason: str,
) -> None:
    with pytest.raises(BadAnswer, match="says RELEASE, but also"):
        judge(**change)
    assert reasons(judge(verdict="HOLD", **change), CHECKLIST) == [reason]


def test_a_hold_needs_a_reason() -> None:
    with pytest.raises(BadAnswer, match="says HOLD but gives no reason"):
        judge(verdict="HOLD")


@pytest.mark.parametrize(("change", "why"), [
    ({"verdict": "PASS"}, "'PASS' is not a verdict"),
    ({"items": MET[:1]}, "once each"), ({"items": [*MET, MET[0]]}, "once each"),
    ({"items": [MET[0], {**MET[1], "line": 3}]}, "does not exist"),
    ({"items": [MET[0], {**MET[1], "file": "no.py"}]}, "does not exist"),
    ({"items": [MET[0], {**MET[1], "met": "yes"}]}, "true or false"),
    ({"not_checked": [{"what": "Azure", "matters": "no"}]}, "true or false"),
    ({"title": " "}, "blank entry"), ({"title": "#"}, "blank entry"),
    ({"title": None}, "wrong shape"), ({"notes": "abc"}, "not a list"),
    ({"problems": [None]}, "wrong shape"),
])
def test_a_verdict_that_does_not_add_up_is_refused(change: dict[str, Any], why: str) -> None:
    with pytest.raises(BadAnswer, match=why):
        judge(**change)


@pytest.mark.parametrize(("title", "fitted"), [
    ("Fixes #12 for @someone [skip ci]", "Fixes 12 for someone skip ci"),
    ("x" * 70, "x" * 70), ("x" * 71, "x" * 70),
    ("a" * 70 + " b", "a" * 70), ("a" * 68 + ", and more", "a" * 68),
])
def test_a_poor_title_is_put_right(title: str, fitted: str) -> None:
    assert judge(title=title)["title"] == fitted


def test_the_release_manager_sees_the_reviews_only_for_its_verdict() -> None:
    first = checklist_prompt("the contract", 1)
    second = verdict_prompt("the contract", "the list", "the change", "the reviews")
    for part in ("the contract\n", "the list\n", "the change\n", "the reviews\n"):
        assert part in second
    assert "earlier reviews" not in first and "earlier reviews" in second
