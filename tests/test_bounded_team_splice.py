"""Splice: a team where each role can have another AI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from astromech.operations import PreIssuanceFailure
from samples.cli.bounded_team import setupcheck
from samples.cli.bounded_team.agent import CLAUDE_CODE, CODEX, GEMINI, GROK
from samples.cli.bounded_team.contract import as_markdown
from samples.cli.bounded_team.roles import (
    CREWS, DOLLARS, SPLICE, TOKENS, approved_role, crew, plain_model, team_by_ai, terms,
)
from samples.cli.bounded_team.runlog import RunLog, Speaker

MIXED = "coder=Codex/gpt-6.2-sol:high, enforcer=Gemini/gemini-helium:low, planner=Grok/grok-4.7"
ALL_CODEX = ", ".join(f"{role}=Codex/gpt-6.2-sol" for role in (
    "coder", "enforcer", "code-reviewer", "release-manager"))


def test_each_role_gets_its_own_ai() -> None:
    team = crew(SPLICE, MIXED)
    assert (team.coder.models, team.coder.model, team.coder.effort) == (
        CODEX, "gpt-6.2-sol", "high")
    # What that AI lets the role do comes with it, and so do its ways with names and effort.
    assert team.coder.tools == CREWS[CODEX].coder.tools
    assert (team.enforcer.models, team.enforcer.model) == (GEMINI, "gemini-helium-low")
    assert team.planner == CREWS[GROK].planner
    assert team.code_reviewer == CREWS[CLAUDE_CODE].code_reviewer  # it wasn't named


@pytest.mark.parametrize("models,change", [
    (SPLICE, "coder=Splice/gpt-6.2-sol"), (SPLICE, "coder=Other/gpt-6.2-sol"),
    (SPLICE, "coder=Codx/claude-opus-5-6"), (SPLICE, "coder=Splice/claude-opus-5-6"),
    (SPLICE, "coder=Codex/"), (CLAUDE_CODE, "coder=Codex/gpt-6.2-sol"),
    (CLAUDE_CODE, "coder=ClaudeCode/claude-opus-5-6")])
def test_an_ai_that_makes_no_sense_is_refused(models: str, change: str) -> None:
    with pytest.raises(PreIssuanceFailure, match="crew: coder: "):
        crew(models, change)


def test_only_geminis_names_end_with_the_effort() -> None:
    assert plain_model(crew(GEMINI, "coder=gemini-4-neon:max").coder) == "gemini-4-neon"
    assert plain_model(crew(CODEX, "coder=codex-max:max").coder) == "codex-max"


def test_the_contract_keeps_each_ones_ai() -> None:
    contract = terms("plan-1", "me/tool", "main", SPLICE, MIXED)
    for speaker, role in ((Speaker.CODER, "coder"), (Speaker.ENFORCER, "enforcer"),
                          (Speaker.RELEASE_MANAGER, "release_manager")):
        assert approved_role(contract, speaker) == getattr(crew(SPLICE, MIXED), role)
    assert {ai: [member["role"] for member in members]
            for ai, members in team_by_ai(contract).items()} == {
        CODEX: ["Coder"], GEMINI: ["Enforcer"], CLAUDE_CODE: ["Code Reviewer", "Release Manager"]}


@pytest.mark.parametrize("changes,dollars,tokens", [
    ("", DOLLARS, None), (MIXED, DOLLARS, TOKENS), (ALL_CODEX, None, TOKENS)])
def test_the_limits_are_those_its_ais_can_be_held_to(
    changes: str, dollars: int | None, tokens: int | None,
) -> None:
    limits = terms("plan-1", "me/tool", "main", SPLICE, changes)["limits"]
    assert (limits.get("dollars"), limits.get("tokens")) == (dollars, tokens)


def test_the_owner_reads_who_is_which_ai() -> None:
    contract = {"job": "Do it", "requirements": [], "files": [], "not_in_scope": [],
                "suggestions": [], "commit": "abc", "planner": "Planner",
                **terms("plan-1", "me/tool", "main", SPLICE, MIXED)}
    said = as_markdown(contract, "f1f2")
    assert "- Codex is the Coder\n  - They work by running commands in Codex's sandbox" in said
    assert "- Gemini is the Enforcer\n  - They have only the tools listed" in said
    assert "- Claude Code is the Code Reviewer and the Release Manager\n" in said
    assert ("once it has spent $15 at list price for Claude Code's part or used 1,500,000 "
            "tokens for the others'") in said
    assert "the same again, up to $15 more for Claude Code's part. There is no Round 3" in said
    assert "- Coder: gpt-6.2-sol, high effort, up to 30 minutes a call." in said
    assert "- Code Reviewer: claude-opus-5-6, high effort, up to 15 minutes and $3 a call." in said


def test_round_two_adds_no_dollars_if_claude_builds_nothing() -> None:
    changes = "coder=Codex/a, enforcer=Gemini/b, code-reviewer=Grok/c"
    contract = {"job": "Do it", "requirements": [], "files": [], "not_in_scope": [],
                "suggestions": [], "commit": "abc", "planner": "Planner",
                **terms("plan-1", "me/tool", "main", SPLICE, changes)}
    assert "Round 2: the same again. There is no Round 3" in as_markdown(contract, "f1f2")


@pytest.mark.parametrize("lens_temper,geminis", [
    ("", ["gemini-helium-high"]), ("a folder", ["gemini-helium-high", "gemini-helium-low"])])
def test_each_ai_is_asked_about_its_own_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lens_temper: str, geminis: list[str],
) -> None:
    asked: list[Mapping[str, Sequence[str]]] = []

    def problems(wanted: Mapping[str, Sequence[str]], claude: Sequence[str]) -> list[str]:
        asked.append(wanted)
        return []

    monkeypatch.setattr(setupcheck, "team_problems", problems)
    assert setupcheck._crew_problems({
        "models": SPLICE, "lens-temper": lens_temper,
        "crew": "planner=Gemini/gemini-helium, coder=Codex/sol, "
                "lens-reviewer=Gemini/gemini-helium:low",
    }, (), RunLog(tmp_path / "plan-1.log")) == []
    assert asked == [
        {GEMINI: geminis, CODEX: ["sol"], CLAUDE_CODE: ["claude-opus-5-6"] * 3}]


def test_every_ai_in_the_team_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, list[str]]] = []

    def unknown(ai: str, wanted: Sequence[str]) -> list[str]:
        asked.append((ai, list(wanted)))
        return []

    monkeypatch.setattr(setupcheck, "unknown_models", unknown)
    monkeypatch.setattr(setupcheck, "ai_problems", lambda ai, claude: [])
    assert setupcheck.team_problems({CODEX: ["a"], GROK: ["b", "c"]}, ()) == []
    assert asked == [(CODEX, ["a"]), (GROK, ["b", "c"])]
    asked.clear()
    monkeypatch.setattr(setupcheck, "ai_problems", lambda ai, claude: [f"{ai} is signed out"])
    assert setupcheck.team_problems({CODEX: ["a"], GROK: ["b"]}, ()) == [
        "Codex is signed out", "Grok is signed out"]
    assert asked == []
