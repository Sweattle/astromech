"""The bounded team's rules for strikes, rounds and accepted code, on plain records."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from samples.cli.bounded_team.record import (
    Attempt, Record, ReleaseRecord, Verdict, load_record, load_release,
)
from samples.cli.bounded_team.runlog import Speaker

FILES, ENFORCER, REVIEWER = Speaker.ASTROMECH, Speaker.ENFORCER, Speaker.CODE_REVIEWER


def yes(by: Speaker, *met: str) -> Verdict:
    return Verdict(by.value, True, "", met=met)


def no(by: Speaker, *findings: str, again: bool = False) -> Verdict:
    return Verdict(by.value, False, "", findings or ("wrong",), again=again)


def attempt(tree: str, *verdicts: Verdict) -> Attempt:
    """An attempt whose verdicts are about the code it handed in."""
    return Attempt(tree, [replace(verdict, tree=tree) for verdict in verdicts])


def record(*attempts: list[Verdict]) -> Record:
    """A record in which every attempt changed the code."""
    return Record("contract", attempts=[
        attempt(f"tree-{number}", *said) for number, said in enumerate(attempts, start=1)])


def struck(of: Record) -> list[tuple[str, str]]:
    return [(verdict.tree, verdict.by) for verdict in of.strikes]


@pytest.mark.parametrize("judge", [FILES, ENFORCER, REVIEWER])
def test_a_first_look_is_free(judge: Speaker) -> None:
    assert struck(record([no(judge)])) == []


def test_every_later_look_that_finds_a_problem_is_a_strike() -> None:
    looks = record([no(ENFORCER, "old")], [no(ENFORCER, "old", again=True)],
                   [no(ENFORCER, "new")])
    assert struck(looks) == [("tree-2", "Enforcer"), ("tree-3", "Enforcer")]


def test_a_look_that_passes_uses_up_the_free_one() -> None:
    assert struck(record([yes(FILES)], [no(FILES)])) == [("tree-2", "Astromech")]


def test_each_judge_has_a_free_look_and_they_share_the_strikes() -> None:
    looks = record([no(FILES)], [yes(FILES), no(ENFORCER)],
                   [yes(FILES), yes(ENFORCER), no(REVIEWER)], [no(FILES)],
                   [yes(FILES), no(REVIEWER)])
    assert struck(looks) == [("tree-4", "Astromech"), ("tree-5", "Code Reviewer")]


def test_round_two_starts_with_no_strikes_and_gives_no_second_free_look() -> None:
    looks = record([no(ENFORCER)], [no(ENFORCER)], [no(ENFORCER)])
    looks.round_two = 3
    assert struck(looks) == []
    looks.attempts.append(attempt("tree-4", no(ENFORCER)))
    assert struck(looks) == [("tree-4", "Enforcer")]


def test_a_judge_that_had_no_look_in_round_one_has_its_free_one_in_round_two() -> None:
    looks = record([no(ENFORCER)], [yes(ENFORCER), no(REVIEWER)], [no(REVIEWER)])
    looks.round_two = 1
    assert struck(looks) == [("tree-3", "Code Reviewer")]


def three_strikes(again: bool = False) -> Record:
    return record([no(ENFORCER)], [no(ENFORCER)], [no(ENFORCER, again=again)], [no(ENFORCER)])


def test_a_round_is_over_at_three_strikes_and_not_before() -> None:
    looks = three_strikes()
    assert looks.stuck(3, None) == "3 strikes: each fix brings a new problem"
    looks.attempts.pop()
    assert looks.stuck(3, None) is None


def test_the_owner_hears_that_the_same_problem_keeps_coming_back() -> None:
    assert three_strikes(again=True).stuck(3, None) == (
        "3 strikes: the same problem keeps coming back")


@pytest.mark.parametrize(("dollars", "before", "why"), [
    (14.99, 0, None), (15, 0, "it has spent $15.00 at list price"),
    # Round 2 has its own money: what Round 1 spent is not counted.
    (29.99, 15, None), (30, 15, "it has spent $15.00 at list price"),
])
def test_a_round_is_over_once_it_has_spent_its_dollars(
    dollars: float, before: float, why: str | None,
) -> None:
    looks = record([no(ENFORCER)])
    looks.dollars, looks.round_two_from = dollars, before
    assert looks.stuck(3, 15) == why
    assert looks.stuck(3, None) is None  # Codex has no such limit


@pytest.mark.parametrize(("tokens", "before", "why"), [
    (1999, 0, None), (2000, 0, "it has used 2,000 tokens"),
    (3999, 2000, None), (4000, 2000, "it has used 2,000 tokens"),
])
def test_a_round_is_over_once_it_has_used_its_tokens(
    tokens: int, before: int, why: str | None,
) -> None:
    looks = record([no(ENFORCER)])
    looks.tokens, looks.round_two_from_tokens = tokens, before
    assert looks.stuck(3, None, 2000) == why
    assert looks.stuck(3, None) is None


def test_a_build_with_nothing_rejected_is_not_stuck_whatever_it_spent() -> None:
    looks = three_strikes()
    looks.attempts.append(attempt("tree-5", yes(FILES)))
    for one in (looks, record()):
        one.dollars, one.tokens = 99, 9999
        assert one.stuck(3, 15, 2000) is None


def wrong(of: Record) -> list[tuple[str, tuple[str, ...]]]:
    return [(verdict.by, verdict.findings) for verdict in of.still_wrong()]


def test_a_problem_stays_open_until_its_judge_has_looked_again() -> None:
    looks = record([yes(FILES), no(REVIEWER, "a bug")], [no(FILES, "nothing changed")])
    assert wrong(looks) == [("Code Reviewer", ("a bug",)), ("Astromech", ("nothing changed",))]
    # Astromech looks every time, so its last word is out of date at once.
    looks.attempts.append(attempt("tree-3"))
    assert wrong(looks) == [("Code Reviewer", ("a bug",))]
    looks.attempts[-1].verdicts.append(yes(REVIEWER))
    assert wrong(looks) == []


def test_only_a_judges_latest_problems_are_still_wrong() -> None:
    looks = record([no(ENFORCER, "first")], [no(ENFORCER, "second")])
    assert wrong(looks) == [("Enforcer", ("second",))]


def test_the_problems_found_so_far_are_each_listed_once_oldest_first() -> None:
    looks = record([no(FILES, "not agreed")], [no(ENFORCER, "b", "a")],
                   [yes(ENFORCER), no(REVIEWER, "c", "b")])
    assert looks.problems() == ["b", "a", "c"]  # Astromech isn't a reviewer


def test_the_enforcer_is_finished_once_it_has_passed_the_code() -> None:
    looks = record([no(ENFORCER)], [yes(ENFORCER, "here"), no(REVIEWER)], [yes(REVIEWER)])
    enforced = looks.enforced
    assert enforced is not None and (enforced.tree, enforced.met) == ("tree-2", ("here",))
    assert record([no(ENFORCER)], [yes(REVIEWER)]).enforced is None


ALL = [yes(FILES), yes(ENFORCER), yes(REVIEWER)]


@pytest.mark.parametrize(("attempts", "accepted"), [
    ([], False),
    ([ALL], True),
    ([ALL[1:]], False), ([[ALL[0], ALL[2]]], False), ([ALL[:2]], False),
    ([[*ALL[:2], no(REVIEWER)]], False),
    ([ALL, [no(FILES)]], False),
    # The code changed after the Enforcer's pass, so the Code Reviewer must say where
    # each requirement is met.
    ([[*ALL[:2], no(REVIEWER)], [ALL[0], yes(REVIEWER)]], False),
    ([[*ALL[:2], no(REVIEWER)], [ALL[0], yes(REVIEWER, "1. here")]], True),
])
def test_code_is_accepted_only_when_every_judge_passed_it(
    attempts: list[list[Verdict]], accepted: bool,
) -> None:
    assert record(*attempts).accepted is accepted


@pytest.mark.parametrize("judge", [FILES, ENFORCER, REVIEWER])
def test_a_pass_of_other_code_does_not_count(judge: Speaker) -> None:
    looks = record(ALL)
    looks.attempts[0].verdicts = [
        replace(verdict, tree="other") if verdict.by == judge.value else verdict
        for verdict in looks.attempts[0].verdicts]
    assert not looks.accepted
    assert looks.attempts[0].passed(judge) is None
    assert looks.attempts[0].judged_by(judge)


def test_a_saved_record_comes_back_the_same(tmp_path: Path) -> None:
    file = tmp_path / "build-1.build.json"
    saved = Record("contract", 1, 2.5, 300, [
        Attempt("t1", [Verdict("Enforcer", False, "t1", ("a", "b"), ("note",), True)], 1),
        Attempt("t2", [Verdict("Enforcer", True, "t2", met=("1. here",))], 4)], 1, 1.5, 200)
    saved.save(file)
    assert load_record(file) == saved
    assert list(tmp_path.iterdir()) == [file]  # nothing half-written is left


def test_a_record_from_before_rounds_and_costs_can_still_be_read(tmp_path: Path) -> None:
    file = tmp_path / "old.build.json"
    verdict = {"by": "Enforcer", "passed": True, "tree": "t", "findings": [], "notes": []}
    file.write_text(json.dumps({"contract": "c", "retries_used": 1, "attempts": [
        {"tree": "t", "verdicts": [verdict]}, {"tree": "u", "verdicts": []}]}), encoding="utf-8")
    assert load_record(file) == Record("c", 1, attempts=[
        Attempt("t", [Verdict("Enforcer", True, "t")], 1), Attempt("u", [], 2)])


def test_a_saved_release_comes_back_the_same(tmp_path: Path) -> None:
    file = tmp_path / "release-1.release.json"
    saved = ReleaseRecord("contract", 2, tree="t", checklist=[{"id": 1, "what": "x"}],
                          result={"verdict": "RELEASE"}, commit="abc", text="def", url="u")
    saved.save(file)
    assert load_release(file) == saved
