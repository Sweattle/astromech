"""Which stages the panel has a light for."""

from __future__ import annotations

from typing import Any

from astromech.models import Stage
from astromech.panel.lights import lights


def _stages(**changes: dict[str, Any]) -> list[dict[str, Any]]:
    """Two sets of lights, with a spare go on the first and a second round after a gate."""
    rows: list[dict[str, Any]] = [{"id": "start"}]
    for says, tries in (("Round 1", ("1", "1b", "2")), ("Round 2", ("r1", "r2"))):
        if says == "Round 2":
            rows.append({"id": "gate", "gated": True, "light": "code-1", "light_says": says})
        rows += [{"id": f"{name}-{one}", "light": f"{name}-{one.strip('rb')}",
                  "light_says": says} for one in tries for name in ("code", "review")]
    return [{"state": "not-started", "past": [], **row,
             **changes.get(row["id"].replace("-", "_"), {})} for row in rows]


DONE: dict[str, Any] = {"state": "completed"}
BACK: dict[str, Any] = {"state": "completed", "sent_back": True}
GOING: dict[str, Any] = {"state": "in-progress"}
IDLE: dict[str, Any] = {"state": "completed", "idle": True}
ROUND_1: dict[str, dict[str, Any]] = {"code_1": DONE, "review_1": BACK, "code_1b": DONE, "review_1b": BACK,
           "code_2": DONE, "review_2": BACK}


def _shown(asking: str | None = None, **changes: dict[str, Any]) -> list[str]:
    return [stage["id"] for stage in lights(_stages(**changes), asking)]


def test_stages_that_share_a_light_are_shown_once() -> None:
    assert _shown() == ["start", "code-1", "review-1", "code-2", "review-2"]


def test_a_spare_go_uses_the_same_light_again() -> None:
    assert _shown(code_1=DONE, review_1=BACK, code_1b=GOING) == [
        "start", "code-1b", "review-1", "code-2", "review-2"]


def test_a_spare_go_that_was_not_needed_leaves_the_light_alone() -> None:
    assert _shown(code_1=DONE, review_1=DONE, code_1b=IDLE, review_1b=IDLE) == [
        "start", "code-1", "review-1", "code-2", "review-2"]


def test_a_light_that_was_passed_over_waits_for_its_spare_go() -> None:
    assert _shown(code_1=BACK, review_1=IDLE)[2] == "review-1b"
    assert _shown(code_1=DONE, review_1=IDLE, review_1b=IDLE)[2] == "review-1"


def test_the_question_is_on_the_first_light_and_the_rest_stay_as_they_were() -> None:
    assert _shown("gate", **ROUND_1) == ["start", "gate", "review-1b", "code-2", "review-2"]


def test_every_light_starts_again_with_the_next_round() -> None:
    assert _shown(None, **ROUND_1, gate=DONE, code_r1=GOING) == [
        "start", "code-r1", "review-r1", "code-r2", "review-r2"]


def test_a_later_try_uses_the_usual_time_of_the_first() -> None:
    code = lights(_stages(code_1={**DONE, "past": [2.0]}, code_1b=GOING))[1]
    assert (code["id"], code["past"]) == ("code-1b", [2.0])
    # An approval isn't the same work, so it has no usual time.
    assert lights(_stages(code_1={**DONE, "past": [2.0]}), "gate")[1]["past"] == []


def test_a_light_does_not_make_it_another_stage() -> None:
    assert Stage("code-1", light="code", light_says="Round 1") == Stage("code-1")
