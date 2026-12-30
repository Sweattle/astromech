"""The models the team's picker offers: their names, and which are older."""

from __future__ import annotations

from typing import Any

import pytest

from astromech.models import Model
from samples.cli.bounded_team import codex, gemini, grok
from samples.cli.bounded_team.agent import GEMINI
from samples.cli.bounded_team.modellist import EFFORTS, claude_models, name_of, with_older
from samples.cli.bounded_team.roles import CREWS, MODELS, crew


@pytest.mark.parametrize("model,name", [
    ("claude-opus-5-6", "Opus 5.6"), ("claude-fable-5", "Fable 5"), ("gpt-6.2-sol", "GPT-6.2 Sol"),
    ("grok-4.7", "Grok 4.7"), ("gemini-4-hydrogen", "Gemini Hydrogen"),
    ("gemini-helium", "Gemini Helium"), ("somebody-elses", "Somebody Elses"),
])
def test_a_model_has_the_name_people_use(model: str, name: str) -> None:
    assert name_of(model) == name


def test_an_older_model_says_which_is_the_newest() -> None:
    names = ["a-9", "a-10", "a-10.1", "b-2", "a-1"]
    found = {model.value: model.newer for model in with_older(Model(name, name) for name in names)}
    assert found == {"a-9": "a-10.1", "a-10": "a-10.1", "a-10.1": "", "b-2": "", "a-1": "a-10.1"}


def test_claudes_usual_models_are_among_those_to_pick() -> None:
    models = {model.value: model for model in claude_models()}
    choice = next(choice for choice in MODELS.choices if choice.value == "ClaudeCode")
    for role in choice.crew:
        assert models[role.model].newer == "" and role.effort in models[role.model].efforts


def test_codexs_models_are_the_ones_it_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    def one(model: str, hidden: bool = False) -> dict[str, Any]:
        return {"model": model, "description": f"About {model}", "hidden": hidden,
                "supportedReasoningEfforts": [
                    {"reasoningEffort": effort} for effort in ("high", "low", "persistent")]}

    monkeypatch.setattr(codex, "find", lambda: ("codex",))
    monkeypatch.setattr(codex, "codex_models", lambda command: [
        one("gpt-7-sol"), one("gpt-6.9-sol"), one("gpt-7-inside", hidden=True)])
    assert codex.models() == [
        Model("gpt-7-sol", "GPT-7 Sol", "About gpt-7-sol", ("low", "high")),
        Model("gpt-6.9-sol", "GPT-6.9 Sol", "About gpt-6.9-sol", ("low", "high"), "gpt-7-sol")]
    assert codex.unknown_models(["gpt-7-inside"]) == []  # it can still be used by name


def test_groks_models_are_only_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grok, "_have", lambda: ["default", "grok-4.7", "claude-x-1", "grok-4.6"])
    assert [(model.value, model.newer) for model in grok.models()] == [
        ("grok-4.7", ""), ("grok-4.6", "grok-4.7")]


def test_geminis_models_are_listed_once_with_every_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gemini, "_have", lambda: [
        "gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-low", "gemini-pro-orchestrator",
        "gemini-helium-medium", "claude-x-1-low"])
    models = gemini.models()
    assert [(model.value, model.efforts) for model in models] == [
        ("gemini-4-neon", ("low", "high", "xhigh")), ("gemini-helium", ("medium",))]
    assert all(model.description for model in models)  # agy has none, so they are ours
    # What the picker writes is a name that agy has.
    assert crew(GEMINI, "coder=gemini-4-neon:xhigh").coder.model == "gemini-4-neon-xhigh"


@pytest.mark.parametrize("choice", [
    one for one in MODELS.choices if one.connection is None], ids=lambda choice: choice.value)
def test_what_the_picker_writes_for_the_usual_crew_changes_nothing(choice: Any) -> None:
    every = ", ".join(f"{role.value}={role.ai and role.ai + '/'}{role.model}:{role.effort}"
                      for role in choice.crew)
    assert crew(choice.value, every) == CREWS[choice.value]
    assert crew(choice.value, ",") == CREWS[choice.value]  # it writes this over a variable
    assert {role.value for role in choice.crew if role.reviews == "coder"} == {
        "enforcer", "code-reviewer"}
    assert all(role.effort in EFFORTS and role.description for role in choice.crew)
