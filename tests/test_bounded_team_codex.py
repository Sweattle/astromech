"""The team with Codex doing the work, with a pretend Codex."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from astromech.operations import PreIssuanceFailure
from astromech.opencode import DEEPSEEK, QWEN
from samples.cli.bounded_team import build, codex
from samples.cli.bounded_team.agent import CLAUDE_CODE, CODEX
from samples.cli.bounded_team.codex import only_looks
from samples.cli.bounded_team.roles import CREWS, MODELS, SPLICE, approved_role, crew, terms
from samples.cli.bounded_team.runlog import Speaker
from samples.cli.bounded_team.setupcheck import ai_problems
from tests.bounded_team import PYTHON
from tests.test_bounded_team_build import (
    DONE, FILE, GOOD_CODE, MET, PASS, REJECT, WAITING, BuildRun,
)
from tests.test_bounded_team_contract import GOOD, Bench

# Prints the next reply in its folder, after making the changes that came with it.
_PRETEND_CODEX = """
import json, pathlib, sys
folder = pathlib.Path(sys.argv[1])
if "login" in sys.argv:
    if (folder / "no-answer").exists():
        sys.exit("Error loading configuration")
    if (folder / "signed-out").exists():
        print("Not logged in", file=sys.stderr)
        sys.exit(0 if (folder / "loses-exit-code").exists() else 1)
if "exec" not in sys.argv:
    sys.exit()
number = len(list(folder.glob("prompt-*")))
(folder / f"prompt-{number}").write_bytes(sys.stdin.buffer.read())
(folder / f"arguments-{number}").write_text(json.dumps(sys.argv[2:]), encoding="utf-8")
reply = folder / f"reply-{number}"
if not reply.exists():
    sys.exit("no reply left")
reply = json.loads(reply.read_text(encoding="utf-8"))
for name, content in reply["changes"].items():
    pathlib.Path(name).write_text(content, encoding="utf-8")
for event in reply["events"]:
    print(json.dumps(event), flush=True)
"""


def _item(**item: Any) -> dict[str, Any]:
    return {"type": "item.completed", "item": item}


class PretendCodex:
    def __init__(self, folder: Path) -> None:
        self._folder = folder / "pretend-codex"
        self._folder.mkdir()
        script = self._folder / "codex.py"
        script.write_text(_PRETEND_CODEX, encoding="utf-8")
        self.command = (*PYTHON, str(script), str(self._folder))
        self._lined_up = 0

    def reply(self, *events: dict[str, Any], changes: dict[str, str] | None = None) -> None:
        (self._folder / f"reply-{self._lined_up}").write_text(
            json.dumps({"events": events, "changes": changes or {}}), encoding="utf-8")
        self._lined_up += 1

    def answer(self, answer: Any, *before: dict[str, Any],
               changes: dict[str, str] | None = None, tokens: int = 1000) -> None:
        self.reply(
            {"type": "thread.started", "thread_id": "1"}, {"type": "turn.started"}, *before,
            _item(type="agent_message", text=json.dumps(answer)),
            {"type": "turn.completed", "usage": {
                "input_tokens": tokens + 5000, "cached_input_tokens": 5000,
                "cache_write_input_tokens": 0, "output_tokens": 100}}, changes=changes)

    def sign_out(self) -> None:
        self.note("signed-out")

    def note(self, name: str) -> None:
        (self._folder / name).touch()

    @property
    def calls(self) -> list[list[str]]:
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in sorted(self._folder.glob("arguments-*"))]


@pytest.fixture
def pretend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PretendCodex:
    made = PretendCodex(tmp_path)
    monkeypatch.setattr(codex, "find", lambda: made.command)
    return made


@pytest.fixture
def run(tmp_path: Path, pretend: PretendCodex) -> BuildRun:
    started = BuildRun(tmp_path)
    started.contract |= terms("plan-1", str(tmp_path / "original"), "main", CODEX)
    started.lock()
    return started


class CodexBench(Bench):
    @property
    def parameters(self) -> dict[str, str]:
        return {**super().parameters, "models": CODEX}


@pytest.mark.io
def test_the_choice_goes_in_the_contract_with_what_to_know_about_it(
    tmp_path: Path, pretend: PretendCodex,
) -> None:
    bench = CodexBench(tmp_path)
    pretend.answer(GOOD)
    bench.run()
    saved = json.loads((bench.state / "plan-1.contract.json").read_text(encoding="utf-8"))
    assert saved["models"] == "Codex"
    assert saved["planner"] == "Planner, gpt-6.2-sol, high effort"
    assert approved_role(saved, Speaker.CODER) == CREWS[CODEX].coder
    readable = (bench.state / "plan-1.contract.md").read_text(encoding="utf-8")
    for part in ("- Coder: gpt-6.1-sol, medium effort, up to 30 minutes a call",
                 "told not to run the project's code",
                 "at 3 strikes, or once it has used 1,500,000 tokens"):
        assert part in readable
    assert "$" not in readable


@pytest.mark.io
def test_a_good_job_is_built(run: BuildRun, pretend: PretendCodex) -> None:
    pretend.answer(
        {"summary": "Done", "conflict": ""},
        _item(type="agent_message", text="x should be 2, so I am changing it."),
        _item(type="command_execution", command="pwsh.exe -Command 'Get-Content a.py'",
              exit_code=0),
        _item(type="command_execution", command="pwsh.exe -Command 'python a.py'", exit_code=1),
        _item(type="file_change", changes=[]), changes=GOOD_CODE)
    pretend.answer({**PASS, "requirements": [MET]})
    pretend.answer(PASS)
    assert run.run() == DONE, run.printed

    coder, enforcer, _ = pretend.calls
    assert coder[coder.index("--model") + 1] == "gpt-6.1-sol"
    assert coder[coder.index("--sandbox") + 1] == "workspace-write"
    assert enforcer[enforcer.index("--sandbox") + 1] == "read-only"
    for call in pretend.calls:
        assert "--ignore-user-config" in call and "web_search=disabled" in call
        assert not any("bypass" in part or "full-access" in part for part in call)

    for part in ("SAYS: x should be 2", f"EDIT: {FILE}", "  - x = 1", "  + x = 2",
                 "RAN: python a.py (it failed)",
                 "Tokens for the Coder (gpt-6.1-sol), attempt 1: normal input 1000, "
                 "cache writes 0, cache reads 5000, output 100"):
        assert part in run.log
    assert "Get-Content" not in run.log
    assert run.record["tokens"] == 3300
    [file] = run.state.glob("*.usage.json")
    assert json.loads(file.read_text(encoding="utf-8")) == {
        "agents": {"Code": 1100, "Enforce": 1100, "Review": 1100},
        "read": 18000, "cached": 15000, "limit": 0}


@pytest.mark.io
def test_it_asks_once_it_has_used_the_tokens(run: BuildRun, pretend: PretendCodex) -> None:
    pretend.answer({"summary": "Done", "conflict": ""}, changes=GOOD_CODE, tokens=1_500_000)
    pretend.answer({**REJECT, "requirements": [MET]})
    assert run.run() == WAITING, run.printed
    assert "it has used 1,501,200 tokens" in run.log


@pytest.mark.io
def test_a_failed_call_stops_with_the_reason(run: BuildRun, pretend: PretendCodex) -> None:
    pretend.reply({"type": "error", "message": "Reconnecting"},
                  {"type": "turn.failed", "error": {"message": "You've hit your usage limit"}})
    run.run()
    assert "the Coder stopped: You've hit your usage limit" in run.log
    assert "Codex reported no token counts" in run.log


@pytest.mark.io
def test_an_answer_that_is_not_in_the_format_is_asked_for_again(
    run: BuildRun, pretend: PretendCodex,
) -> None:
    pretend.answer("Done!")
    pretend.answer({"summary": "Done", "conflict": ""}, changes=GOOD_CODE)
    pretend.answer({**PASS, "requirements": [MET]})
    pretend.answer(PASS)
    assert run.run() == DONE, run.printed
    assert run.record["retries_used"] == 1


@pytest.mark.io
def test_codex_must_be_installed_and_signed_in(
    pretend: PretendCodex, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ai_problems(CODEX, ("no such claude",)) == []  # Claude isn't needed for it
    pretend.sign_out()
    assert "Codex is signed out" in ai_problems(CODEX, ())[0]
    pretend.note("loses-exit-code")
    assert "Codex is signed out" in ai_problems(CODEX, ())[0]
    pretend.note("no-answer")
    assert "could not check whether Codex is signed in" in ai_problems(CODEX, ())[0]
    monkeypatch.setattr(codex, "find", lambda: None)
    assert "isn't installed" in ai_problems(CODEX, ())[0]


def test_there_is_a_crew_for_every_choice() -> None:
    teams = [choice for choice in MODELS.choices if choice.crew]
    assert [choice.value for choice in teams] == list(CREWS)
    waiting = [choice for choice in MODELS.choices if not choice.crew]
    assert [choice.value for choice in waiting] == []  # every droid runs now
    for choice in waiting:  # a droid with nothing to run holds Run, and says why
        assert choice.check is not None and "isn't wired up yet" in choice.check()
        with pytest.raises(PreIssuanceFailure):
            crew(choice.value)
    for choice in teams:  # the panel's hologram says what each role really has
        team = CREWS[choice.value]
        roles = (team.planner, *team.team, team.lens_reviewer)
        assert [row[2] for row in choice.details.rows] == [f"{role.effort} effort" for role in roles]
        assert "Only the Coder can change files." in choice.details.note
    for name, one in CREWS.items():
        if name == SPLICE:
            continue
        assert {role.models for role in (one.planner, *one.team)} == {name}
        if name not in (QWEN, DEEPSEEK):  # these two are one model for every role
            assert one.coder.model != one.code_reviewer.model
    with pytest.raises(PreIssuanceFailure, match="--models ClaudeCode or Codex"):
        crew("Other")


@pytest.mark.io
def test_each_roles_model_can_be_set_and_goes_in_the_contract(
    tmp_path: Path, pretend: PretendCodex,
) -> None:
    chosen = "planner=model-a, coder = model-b:high ,, release-manager=model-c"

    class Chosen(CodexBench):
        @property
        def parameters(self) -> dict[str, str]:
            return {**super().parameters, "crew": chosen}

    bench = Chosen(tmp_path)
    pretend.answer(GOOD)
    bench.run()
    [call] = pretend.calls
    assert call[call.index("--model") + 1] == "model-a"
    saved = json.loads((bench.state / "plan-1.contract.json").read_text(encoding="utf-8"))
    usual = CREWS[CODEX]
    assert saved["planner"] == "Planner, model-a, high effort"
    assert {member["role"]: member["model"] for member in saved["team"]} == {
        "Coder": "model-b", "Enforcer": usual.enforcer.model,
        "Code Reviewer": usual.code_reviewer.model, "Release Manager": "model-c"}
    coder = approved_role(saved, Speaker.CODER)
    assert (coder.model, coder.effort) == ("model-b", "high")


@pytest.mark.parametrize("models", CREWS)
def test_every_role_of_every_ai_can_be_changed(models: str) -> None:
    names = ("planner", "coder", "enforcer", "code-reviewer", "release-manager", "lens-reviewer")
    team = crew(models, ",".join(f"{name}=claude-mine:max" for name in names))
    roles = (team.planner, *team.team, team.lens_reviewer)
    assert len(roles) == len(names)
    assert all(role.model.startswith("claude-mine") and role.effort == "max" for role in roles)
    assert crew(models) == crew(models, " , ") == CREWS[models]


def test_a_model_without_an_effort_keeps_the_roles_own() -> None:
    assert crew(CODEX, "coder=model-a").coder.effort == CREWS[CODEX].coder.effort
    coder = crew(CLAUDE_CODE, "coder=vendor.claude-a-v1:0").coder  # its own colon
    assert (coder.model, coder.effort) == (
        "vendor.claude-a-v1:0", CREWS[CLAUDE_CODE].coder.effort)


@pytest.mark.parametrize("models,changes,said", [
    (CODEX, "coder=a model", "coder: 'a model' isn't the name of a model"),
    (CODEX, "coder=a&calc", "coder: 'a&calc' isn't the name of a model"),
    (CODEX, "lens-reviewer=--full-auto", "lens-reviewer: '--full-auto' isn't"),
    (CODEX, "coder", "coder: '' isn't the name of a model"),
    (CODEX, "coder=model-a:hihg", "coder: 'hihg' isn't an effort: pick low, medium"),
    (CODEX, "coder=model-a:", "coder: '' isn't an effort: pick low, medium"),
    (CODEX, "codr=model-a", "no role called 'codr': pick planner, coder"),
    (CODEX, "coder=model-a, coder=model-b", "coder is there twice"),
    (CLAUDE_CODE, "coder=claude-opus-5-6:ultra", "isn't an effort: pick low, medium, high, xhigh, max"),
    (CLAUDE_CODE, "coder=opus", "coder: give the full name of a Claude model"),
    (CLAUDE_CODE, "planner=gpt-6.2-sol", "planner: give the full name of a Claude model"),
])
def test_a_change_that_makes_no_sense_is_refused(models: str, changes: str, said: str) -> None:
    with pytest.raises(PreIssuanceFailure, match=re.escape(said)):
        crew(models, changes)


def test_a_model_codex_does_not_have_stops_the_run_before_it_costs_anything(
    pretend: PretendCodex, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex, "codex_models", lambda command: [
        {"model": "model-a"}, {"model": "model-b"}])
    assert codex.unknown_models(["model-b", "model-a"]) == []
    [problem] = codex.unknown_models(["model-a", "modle-b", "modle-b"])
    assert "no model called modle-b" in problem and "model-a, model-b" in problem
    monkeypatch.setattr(codex, "codex_models", lambda command: [])  # it can't say
    assert codex.unknown_models(["modle-b"]) == []
    assert not pretend.calls


@pytest.mark.parametrize("typed", [
    "Get-Content -LiteralPath calc.py", "Get-ChildItem; Get-Content a.py | Select-String x",
    "git diff HEAD", "rg -n total src && cat a.py", "Get-Content a.py\nGet-Content b.py",
])
def test_reading_is_not_worth_a_line(typed: str) -> None:
    assert only_looks(typed)


@pytest.mark.parametrize("typed", [
    "python a.py", "Get-Content a.py; python a.py", "echo hi > a.py", "git commit -m x",
    "cat $(python a.py)", "Get-Item a.py | ForEach-Object { python $_ }", "git",
    "find . -exec python {} +", "rg --pre python x", "Set-Content a.py x", "find . -delete",
])
def test_anything_else_is(typed: str) -> None:
    assert not only_looks(typed)


def test_only_plan_asks_which_ai_does_the_work() -> None:
    assert "models" not in [one.name for one in build.runbook.parameters]
