"""Copilot and Fusion, with a pretend CLI server and no real Git or AI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from astromech.panel.limits import from_copilot
from samples.cli.bounded_team import copilot
from samples.cli.bounded_team.agent import COPILOT, AgentStopped, BadAnswer, NoAnswer
from samples.cli.bounded_team.contract import as_markdown
from samples.cli.bounded_team.roles import CREWS, MODELS, SPLICE, TOKENS, approved_role, crew, terms
from samples.cli.bounded_team.runlog import RunLog, Speaker
from samples.cli.bounded_team.vendors import ask

CODER = CREWS[COPILOT].coder
PLANNER = CREWS[COPILOT].planner
CATALOG: dict[str, Any] = {
    "models": [
        {"id": "auto", "name": "Auto"},
        {"id": CODER.model, "name": "GPT-6.1 Sol", "supportedReasoningEfforts": ["medium", "high"]},
        {"id": PLANNER.model, "name": "GPT-6.2 Sol", "supportedReasoningEfforts": ["high"]},
        {"id": "other", "name": "Other", "policy": {"state": "disabled"}},
    ],
    "auto": {"tiers": [
        {"id": value, "fusionTier": tier, "description": f"{tier} routing",
         "status": {"enabled": True, "pickerVisible": True}}
        for value, tier in (("balance", "standard"), ("hydrafusion", "high"),
                            ("hydrafusion-max", "max"))]},
}
USAGE = {"model": CODER.model, "inputTokens": 1000, "outputTokens": 50,
         "cacheReadTokens": 700, "cacheWriteTokens": 100}
ANSWER = {"summary": "Set x", "conflict": ""}


def event(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": data}


def test_copilot_has_a_crew_contract_and_real_panel_choice() -> None:
    choice = next(choice for choice in MODELS.choices if choice.value == COPILOT)
    assert choice.check is copilot.not_ready and choice.models is copilot.models
    contract = terms("plan-1", "me/tool", "develop", COPILOT)
    assert approved_role(contract, Speaker.CODER) == CODER
    assert contract["limits"]["tokens"] == TOKENS and "dollars" not in contract["limits"]
    assert all("Edit" not in role.tools for role in (
        PLANNER, CREWS[COPILOT].enforcer, CREWS[COPILOT].code_reviewer,
        CREWS[COPILOT].release_manager, CREWS[COPILOT].lens_reviewer))
    mixed = terms("plan-1", "me/tool", "develop", SPLICE, "coder=Copilot/fusion-high")
    assert approved_role(mixed, Speaker.CODER).models == COPILOT
    assert approved_role(mixed, Speaker.CODER).model == "fusion-high"
    text = as_markdown({**contract, "job": "Set x", "requirements": [], "files": [],
                        "not_in_scope": [], "suggestions": [], "commit": "abc",
                        "planner": "Planner"}, "123")
    assert "Copilot Fusion selects the models" in text and "no commands" in text


def test_the_picker_gets_models_and_enabled_fusion_tiers_from_the_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(copilot, "_catalog", lambda: CATALOG)
    offered = copilot.models()
    assert [model.value for model in offered] == [CODER.model, PLANNER.model,
                                                  "fusion-standard", "fusion-high", "fusion-max"]
    assert [model.name for model in offered[-3:]] == [
        "Copilot Fusion Standard", "Copilot Fusion High", "Copilot Fusion Max"]
    assert all(not model.efforts and not model.newer for model in offered[-3:])
    assert copilot.unknown_models(["fusion-high", "other", "missing"]) == [
        f"Copilot has no model called {name} for you. It has "
        + ", ".join(model.value for model in offered) for name in ("other", "missing")]
    hidden = {"auto": {"tiers": [
        {"fusionTier": "high", "status": {"enabled": False, "pickerVisible": True}},
        {"fusionTier": "max", "status": {"enabled": True, "pickerVisible": False}}]}}
    assert copilot._models(hidden) == []


@pytest.mark.parametrize("signed_in,expected", [(True, ""), (False, "signed out"), (None, None)])
def test_sign_in_is_asked_of_the_cli_and_unknown_is_not_signed_out(
    monkeypatch: pytest.MonkeyPatch, signed_in: Any, expected: str | None,
) -> None:
    monkeypatch.setattr(copilot, "find", lambda: ("copilot",))
    asked: list[tuple[Any, str]] = []

    def query(command: Any, method: str) -> dict[str, Any]:
        asked.append((command, method))
        return {"isAuthenticated": signed_in}

    monkeypatch.setattr(copilot, "copilot_says", query)
    if expected is None:
        with pytest.raises(NoAnswer):
            copilot.not_ready()
    else:
        assert expected in copilot.not_ready()
    assert asked == [(("copilot",), "auth.getStatus")]


def test_a_missing_cli_and_one_that_cannot_start_say_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(copilot, "find", lambda: None)
    assert "isn't installed" in copilot.not_ready()
    monkeypatch.setattr(copilot, "find", lambda: ("copilot",))

    def broken(*_: Any) -> Any:
        raise OSError("cannot launch")

    monkeypatch.setattr(copilot, "copilot_says", broken)
    assert "could not start" in copilot.not_ready()


def test_monthly_quota_is_not_guessed_when_the_cli_cannot_report_it() -> None:
    snapshot = {"remainingPercentage": 90.6, "resetDate": "2027-01-01T00:00:00Z"}
    assert from_copilot({"quotaSnapshots": {"premium_interactions": snapshot}}) == [
        {"name": "Month", "used": 9, "resets": 1798761600000.0}]
    assert from_copilot({}) == []
    assert from_copilot({"quotaSnapshots": {"premium_interactions": {}}}) == [
        {"name": "Month", "used": None, "resets": None}]
    assert from_copilot({"quotaSnapshots": {"premium_interactions": {
        **snapshot, "isUnlimitedEntitlement": True}}}) == []



class WorkLog:
    def __init__(self, *_: Any) -> None:
        pass
    def says(self, text: str) -> None:
        pass
    def show_changes(self) -> None:
        pass
    def write(self, text: str, *_: Any) -> None:
        pass


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "events": [event("assistant.usage", **USAGE),
                   event("assistant.message", content=json.dumps(ANSWER)),
                   {"type": "result", "exitCode": 0}],
        "metrics": None, "calls": [], "stderr": "", "raise": None,
    }
    monkeypatch.setattr(copilot, "find", lambda: ("copilot",))
    monkeypatch.setattr(copilot, "_catalog", lambda: CATALOG)
    monkeypatch.setattr(copilot, "WorkLog", WorkLog)

    def run_agent(command: Any, prompt: str, role: Any, folder: Path,
                  add: Any, environment: Any) -> str:
        state["calls"].append((command, prompt, role, folder, environment))
        for one in state["events"]:
            add(json.dumps(one))
        if state["metrics"] is not None:
            Path(command[command.index("--usage-output-file") + 1]).write_text(
                json.dumps(state["metrics"]), encoding="utf-8")
        if state["raise"]:
            raise state["raise"]
        return str(state["stderr"])

    monkeypatch.setattr(copilot, "run_agent", run_agent)
    return state


def call(folder: Path, role: Any = CODER) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    answer = copilot.ask(role, "Set x", {"type": "object"}, folder=folder,
                         log=RunLog(folder / "build.log"), results=results)
    return answer, results


def test_copilot_runs_through_the_shared_process_runner(cli: dict[str, Any], tmp_path: Path) -> None:
    answer, results = call(tmp_path)
    assert answer == ANSWER
    command, prompt, role, folder, environment = cli["calls"][0]
    assert command[0] == "copilot" and "--headless" not in command
    assert role == CODER and folder == tmp_path
    assert command[command.index("--model") + 1] == CODER.model
    assert command[command.index("--reasoning-effort") + 1] == "medium"
    assert "Set x" in prompt and '"type": "object"' in prompt
    assert "--no-custom-instructions" in command and "--disable-builtin-mcps" in command
    assert "--sync-session=off" in command
    assert f"write({tmp_path.as_posix()}/**)" in command
    assert "shell" in command and "write(**/.git/**)" in command
    assert environment["COPILOT_AUTO_UPDATE"] == "false"
    assert results[-1]["usage"] == {"input_tokens": 200, "output_tokens": 50,
        "cache_read_input_tokens": 700, "cache_creation_input_tokens": 100}
    assert (tmp_path / "build.copilot.cli").exists()


def test_reviewers_only_get_reading_tools(cli: dict[str, Any], tmp_path: Path) -> None:
    assert call(tmp_path, PLANNER)[0] == ANSWER
    command = cli["calls"][0][0]
    assert command[command.index("--available-tools") + 1] == "glob,grep,rg,view"
    assert any(name == "--deny-tool" and rule == "write" for name, rule in zip(command, command[1:]))
    assert not any(name == "--allow-tool" and rule.startswith("write")
                   for name, rule in zip(command, command[1:]))


@pytest.mark.parametrize("tier,value", [("standard", "balance"), ("high", "hydrafusion"),
                                      ("max", "hydrafusion-max")])
def test_fusion_uses_cli_routing_and_counts_every_model(
    cli: dict[str, Any], tmp_path: Path, tier: str, value: str,
) -> None:
    cli["events"][0] = event("assistant.usage", **{**USAGE, "routedAutoTier": value})
    cli["metrics"] = {"modelMetrics": {"first": {"usage": USAGE}, "second": {"usage": {
        "inputTokens": 200, "outputTokens": 30, "cacheReadTokens": 100, "cacheWriteTokens": 0}}}}
    assert call(tmp_path, crew(COPILOT, f"coder=fusion-{tier}").coder)[1][-1]["usage"] == {
        "input_tokens": 300, "output_tokens": 80,
        "cache_read_input_tokens": 800, "cache_creation_input_tokens": 100}
    command = cli["calls"][0][0]
    assert command[command.index("--model") + 1] == "auto"
    assert command[command.index("--auto-tier") + 1] == value
    assert "--reasoning-effort" not in command


@pytest.mark.parametrize("events,reason", [
    ([event("session.error", message="Usage limit reached"), {"type": "result", "exitCode": 1}], "Usage limit"),
    ([event("assistant.message", content=json.dumps(ANSWER))], "without reporting"),
    ([event("tool.execution_start", toolName="powershell")], "shouldn't have"),
    ([event("abort", reason="cancelled"), {"type": "result", "exitCode": 0}], "cancelled"),
])
def test_failed_calls_are_not_accepted(cli: dict[str, Any], tmp_path: Path,
                                     events: list[dict[str, Any]], reason: str) -> None:
    cli["events"] = events
    with pytest.raises(AgentStopped, match=reason):
        call(tmp_path)


def test_bad_answers_use_shared_retries_and_failures_keep_token_counts(
    cli: dict[str, Any], tmp_path: Path,
) -> None:
    cli["events"][1] = event("assistant.message", content="not JSON")
    with pytest.raises(BadAnswer):
        call(tmp_path)
    cli["events"] = [event("assistant.usage", **USAGE)]
    cli["raise"] = AgentStopped("time limit")
    used: list[int] = []
    with pytest.raises(AgentStopped, match="time limit"):
        ask(CODER, "Set x", {}, folder=tmp_path, log=RunLog(tmp_path / "job.log"), used=used.append)
    assert used == [350]
