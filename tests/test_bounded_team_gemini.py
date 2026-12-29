"""The team with Gemini doing the work, with a pretend agy."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from astromech.scomp import read_news
from samples.cli.bounded_team import gemini
from samples.cli.bounded_team.agent import GEMINI, AgentStopped, BadAnswer, Role
from samples.cli.bounded_team.roles import CREWS, approved_role, crew, terms
from samples.cli.bounded_team.runlog import RunLog, Speaker
from samples.cli.bounded_team.setupcheck import ai_problems
from samples.cli.bounded_team.vendors import ask
from tests.test_bounded_team_build import DONE, FILE, GOOD_CODE, MET, PASS, BuildRun
from tests.test_bounded_team_contract import GOOD, Bench

# Prints what the real one did, and the next reply in its folder. It keeps what was in its
# private folder, which is gone afterwards.
_PRETEND_AGY = """
import json, os, pathlib, sys
folder, arguments = pathlib.Path(sys.argv[1]), sys.argv[2:]
private = pathlib.Path(arguments[arguments.index("--gemini_dir") + 1])
if arguments[2:] == ["login", "--status"]:
    if (folder / "offline").exists():
        sys.exit('Error: could not verify saved credentials: Post "https://example.com/token"')
    if (folder / "signed-out").exists():
        sys.exit("not signed in; run 'agy login' to sign in")
    sys.exit()
if arguments[2:] == ["models"]:
    print("Fetching available models...\\ngemini-helium-high\\tGemini Helium (High)")
    if not (folder / "no-hydrogen").exists():
        print("gemini-4-hydrogen-medium\\tGemini Hydrogen (Medium)")
    sys.exit()
number = len(list(folder.glob("call-*")))
[agent] = (private / "config" / "agents").iterdir()
(folder / f"call-{number}").write_text(json.dumps({
    "arguments": arguments, "message": json.loads(sys.stdin.buffer.read()),
    "environment": dict(os.environ), "agent": agent.read_text(encoding="utf-8"),
    "settings": json.loads((private / "settings.json").read_text(encoding="utf-8")),
    "format": json.loads((private / "answer-format.json").read_text(encoding="utf-8")),
}), encoding="utf-8")
reply = json.loads((folder / f"reply-{number}").read_text(encoding="utf-8"))
print(json.dumps({"event": "init", "init": {
    "model": arguments[arguments.index("--model") + 1], "tools": ["run_command", "view_file"],
    "permission_mode": "request-review"}}), flush=True)
for name, content in reply["changes"].items():
    pathlib.Path(name).write_text(content, encoding="utf-8")
for event in reply["events"]:
    print(json.dumps(event), flush=True)
"""


def _step(kind: str, state: str = "DONE", **more: Any) -> dict[str, Any]:
    return {"event": "step_update", "step_update": {"step_type": kind, "state": state, **more}}


def _tool(name: str, path: Path | str, error: str = "") -> dict[str, Any]:
    info: dict[str, Any] = {"name": name, "parameters": {"Path": str(path)}}
    if error:
        info["error"] = {"type": "TOOL_ERROR", "message": error}
    return _step("tool", "ERROR" if error else "DONE", tool_name=name, tool_info=info)


def _result(**changes: Any) -> dict[str, Any]:
    return {"event": "result", "result": {
        "status": "SUCCESS", "response": "", "duration_seconds": 7.2, "num_turns": 1,
        "usage": {"input_tokens": 1000, "output_tokens": 100, "thinking_tokens": 60,
                  "cache_read_tokens": 5000, "total_tokens": 1100}, **changes}}


class PretendAgy:
    def __init__(self, folder: Path) -> None:
        self._folder = folder / "pretend-agy"
        self._folder.mkdir()
        script = self._folder / "agy.py"
        script.write_text(_PRETEND_AGY, encoding="utf-8")
        self.command = (sys.executable, str(script), str(self._folder))
        self._lined_up = 0

    def reply(self, *events: dict[str, Any], changes: dict[str, str] | None = None) -> None:
        (self._folder / f"reply-{self._lined_up}").write_text(
            json.dumps({"events": events, "changes": changes or {}}), encoding="utf-8")
        self._lined_up += 1

    def answer(self, answer: Any, *before: dict[str, Any],
               changes: dict[str, str] | None = None) -> None:
        self.reply(*before, _result(structured_output=answer, response=json.dumps(answer)),
                   changes=changes)

    def note(self, name: str) -> None:
        (self._folder / name).touch()

    @property
    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in sorted(self._folder.glob("call-*"))]


@pytest.fixture
def pretend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PretendAgy:
    made = PretendAgy(tmp_path)
    monkeypatch.setattr(gemini, "find", lambda: made.command)
    return made


@pytest.fixture
def run(tmp_path: Path, pretend: PretendAgy) -> BuildRun:
    started = BuildRun(tmp_path)
    started.contract |= terms("plan-1", str(tmp_path / "original"), "main", GEMINI)
    started.lock()
    return started


@pytest.fixture
def work(tmp_path: Path) -> Path:
    made = tmp_path / "work"
    made.mkdir()
    (made / "a.py").write_text("x = 1\n", encoding="utf-8")
    for command in (["init", "--quiet"], ["add", "."],
                    ["-c", "user.name=a", "-c", "user.email=a@example.com",
                     "commit", "--quiet", "-m", "Start"]):
        subprocess.run(["git", *command], cwd=made, check=True)
    return made


class GeminiBench(Bench):
    @property
    def parameters(self) -> dict[str, str]:
        return {**super().parameters, "models": GEMINI}


ENFORCER, CODER = CREWS[GEMINI].enforcer, CREWS[GEMINI].coder


def _ask(work: Path, role: Role = ENFORCER) -> dict[str, Any]:
    return ask(role, "Hello", {"type": "object"}, folder=work,
               log=RunLog(work.parent / "run.log"))


def _log(work: Path) -> str:
    return (work.parent / "run.log").read_text(encoding="utf-8")


def _tools(call: dict[str, Any]) -> list[str]:
    return re.findall(r"^  - (\w+)$", call["agent"], re.MULTILINE)


@pytest.mark.io
def test_the_contract_says_what_to_know_about_it(tmp_path: Path, pretend: PretendAgy) -> None:
    bench = GeminiBench(tmp_path)
    pretend.answer(GOOD)
    bench.run()
    saved = json.loads((bench.state / "plan-1.contract.json").read_text(encoding="utf-8"))
    assert saved["models"] == "Gemini"
    assert approved_role(saved, Speaker.CODER) == CODER
    readable = (bench.state / "plan-1.contract.md").read_text(encoding="utf-8")
    for part in ("- Coder: gemini-4-hydrogen-medium, medium effort, up to 30 minutes a call. "
                 "Tools: Read, Edit, Write\n",
                 "- Enforcer: gemini-helium-high, high effort, up to 15 minutes a call. "
                 "Tools: Read\n",
                 "or search the code", "refuse any outside the work copy",
                 "no operating-system sandbox", "doesn't say what it cost",
                 "or once it has used 1,500,000 tokens"):
        assert part in readable
    assert "$" not in readable and "Grok" not in readable


@pytest.mark.io
def test_a_good_job_is_built(run: BuildRun, pretend: PretendAgy) -> None:
    pretend.answer(
        {"summary": "Done", "conflict": ""},
        _step("agent_response", "ACTIVE", text_delta="x should be 2, "),
        _step("agent_response", text_delta="so I am changing it."),
        _tool("edit_file", run.work / FILE), changes=GOOD_CODE)
    pretend.answer({**PASS, "requirements": [MET]},
                   _step("agent_response", text_delta="CHECKING: x is 2\n"))
    pretend.answer(PASS)
    assert run.run() == DONE, run.printed
    for part in ("SAYS: x should be 2, so I am changing it.", f"EDIT: {FILE}", "  - x = 1",
                 "  + x = 2", "CHECKING: x is 2",
                 "Tokens for the Coder (gemini-4-hydrogen-medium), attempt 1: normal input 1000, "
                 "cache writes not reported, cache reads 5000, output 100"):
        assert part in run.log
    assert run.record["tokens"] == 3300 and run.record["dollars"] == 0

    coder, *reviewers = pretend.calls
    assert _tools(coder) == ["view_file", "replace_file_content", "write_to_file", "finish"]
    denied = coder["settings"]["permissions"]["deny"]
    where = run.work.resolve().as_posix()
    assert {f"write_file({where}/.git)", f"write_file({where}/.agents)"} <= set(denied)
    assert "write_file(*)" not in denied
    assert len(reviewers) == 2
    for call in reviewers:
        assert _tools(call) == ["view_file", "finish"]
        assert "write_file(*)" in call["settings"]["permissions"]["deny"]
    for call in pretend.calls:
        assert {"command(*)", "mcp(*)", "read_url(*)"} <= set(
            call["settings"]["permissions"]["deny"])
        assert call["settings"]["permissions"]["allow"] == []
        assert call["settings"]["allowNonWorkspaceAccess"] is False
        assert call["format"]["additionalProperties"] is False
        said = call["message"]["message"]["content"]
        assert "Make x 2" in said and where in said and f"\n{FILE}" in said
        assert not any("Make x 2" in part for part in call["arguments"])


@pytest.mark.io
def test_it_gets_a_temporary_folder_of_its_own_and_none_of_this_persons_setup(
    work: Path, pretend: PretendAgy, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agy lets an agent write anywhere in the temporary folder."""
    monkeypatch.setenv("GEMINI_API_KEY", "pretend")
    pretend.answer({"a": 1})
    assert _ask(work) == {"a": 1}
    [call] = pretend.calls
    seen, arguments = call["environment"], call["arguments"]
    private = Path(arguments[arguments.index("--gemini_dir") + 1])
    assert Path(seen["TEMP"]).parent == private
    assert seen["TEMP"] == seen["TMP"] == seen["TMPDIR"] != os.environ.get("TEMP")
    assert "GEMINI_API_KEY" not in seen
    assert seen["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"  # it would put the folder back
    assert not private.exists()  # gone with the call


@pytest.mark.parametrize("where", [
    "../outside.txt", ".git/hooks/pre-commit", "sub/.git/config", ".agents/hooks.json"])
@pytest.mark.io
def test_a_change_agy_should_have_refused_stops_the_run(
    work: Path, pretend: PretendAgy, where: str,
) -> None:
    pretend.answer({"a": 1}, _tool("write_file", work / where))
    with pytest.raises(AgentStopped, match="changed a file it shouldn't have"):
        _ask(work, CODER)


@pytest.mark.parametrize(("role", "tool"), [
    (ENFORCER, "write_file"), (ENFORCER, "search_web"), (CODER, "run_command")])
@pytest.mark.io
def test_a_tool_it_should_not_have_stops_it(
    work: Path, pretend: PretendAgy, role: Role, tool: str,
) -> None:
    pretend.answer({"a": 1}, _tool(tool, work / "a.py"))
    with pytest.raises(AgentStopped, match=f"used a tool it shouldn't have: {tool}"):
        _ask(work, role)


@pytest.mark.io
def test_a_refused_tool_is_logged_and_the_answer_still_counts(
    work: Path, pretend: PretendAgy,
) -> None:
    pretend.answer({"a": 1}, _tool("write_file", work / ".git/x", "Matches a deny rule."))
    assert _ask(work, CODER) == {"a": 1}
    assert "FAILED: write_file: Matches a deny rule." in _log(work)


@pytest.mark.io
def test_success_without_an_answer_is_asked_for_again(work: Path, pretend: PretendAgy) -> None:
    pretend.reply(_tool("write_file", work.parent / "outside.txt", "user denied permission"),
                  _result(denied_actions=[{"action": "write_file", "display_name": "Edit"}]))
    with pytest.raises(BadAnswer, match="refused a tool something outside the folder"):
        _ask(work, CODER)
    pretend.reply(_result(response="All done!"))
    with pytest.raises(BadAnswer, match="no answer in the format"):
        _ask(work)
    assert "normal input 1000" in _log(work)  # it used them all the same


_VERDICT = {"type": "object", "required": ["findings", "notes", "requirements", "verdict"]}
_ANSWER = {"findings": [], "notes": [], "requirements": [], "verdict": "PASS"}
_RAW = json.dumps(_ANSWER, separators=(",", ":"))
_MET = "CHECKING: the tests are met."


@pytest.mark.parametrize(("pieces", "logged"), [
    ([_MET + _RAW], ["CHECKING: the tests are met"]),
    ([_MET[:20], _MET[20:] + _RAW[:9], _RAW[9:30], _RAW[30:]], ["CHECKING: the tests are met"]),
    ([_MET + json.dumps(_ANSWER, indent=2)], ["CHECKING: the tests are met"]),
    (["CHECKING: x is {2}"], ["CHECKING: x is {2}"]),
    (["CHECKING: it returns {}"], ["CHECKING: it returns {}"]),
    (['CHECKING: it returns {"a": 1}'], ['CHECKING: it returns {"a": 1}']),
    (["CHECKING: x is {2}." + _RAW], ["CHECKING: x is {2}"]),
    (["CHECKING: it returns {}\n" + _RAW], ["CHECKING: it returns {}"]),
])
@pytest.mark.io
def test_the_log_leaves_the_answer_off_what_it_is_checking(
    work: Path, pretend: PretendAgy, pieces: list[str], logged: list[str],
) -> None:
    steps = [_step("agent_response", "ACTIVE", text_delta=piece) for piece in pieces[:-1]]
    pretend.answer(_ANSWER, *steps, _step("agent_response", text_delta=pieces[-1]))

    assert ask(ENFORCER, "Hello", _VERDICT, folder=work,
               log=RunLog(work.parent / "run.log")) == _ANSWER

    lines = read_news(work.parent / "run.log", 0).lines
    assert [one.text for one in lines if one.text.startswith("CHECKING:")] == logged


@pytest.mark.parametrize("fails", [True, False])
@pytest.mark.io
def test_text_never_done_is_kept_when_the_call_ends(
    work: Path, pretend: PretendAgy, monkeypatch: pytest.MonkeyPatch, fails: bool,
) -> None:
    def stand_in(*arguments: Any) -> str:
        add = arguments[4]
        for piece in ("I will ", "run it."):
            add(json.dumps(_step("agent_response", "ACTIVE", text_delta=piece)))
        if fails:
            raise AgentStopped("ran past its time")
        return ""

    monkeypatch.setattr(gemini, "run_agent", stand_in)
    with pytest.raises(AgentStopped, match="ran past its time" if fails else "gave no reason"):
        _ask(work)

    lines = read_news(work.parent / "run.gemini.cli", 0).lines
    assert [one.text for one in lines] == ["I will run it."]


@pytest.mark.io
def test_an_error_stops_it(work: Path, pretend: PretendAgy) -> None:
    pretend.reply(_result(status="ERROR", error="invalid model selection"))
    with pytest.raises(AgentStopped, match="stopped: invalid model selection"):
        _ask(work)
    pretend.reply()
    with pytest.raises(AgentStopped, match="stopped: it gave no reason"):
        _ask(work)


@pytest.mark.io
def test_a_long_list_of_files_is_cut_short(
    work: Path, pretend: PretendAgy, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gemini, "_MOST_NAMES", 1)
    (work / "b.py").touch()
    pretend.answer({"a": 1})
    _ask(work)
    said = pretend.calls[0]["message"]["message"]["content"]
    assert said.endswith("\na.py\nand 1 more, not listed")


@pytest.mark.io
def test_agy_must_be_installed_and_signed_in_and_have_the_models(
    pretend: PretendAgy, monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = CREWS[GEMINI]
    wanted = [role.model for role in (team.planner, *team.team)]
    assert ai_problems(GEMINI, ("no such claude",)) == []  # Claude isn't needed for it
    assert gemini.unknown_models(wanted) == []
    pretend.note("no-hydrogen")
    [problem] = gemini.unknown_models(wanted)
    assert "no model called gemini-4-hydrogen-medium" in problem
    pretend.note("signed-out")
    assert "Gemini is signed out" in ai_problems(GEMINI, ())[0]
    pretend.note("offline")
    assert "could not check whether Gemini is signed in" in ai_problems(GEMINI, ())[0]
    monkeypatch.setattr(gemini, "find", lambda: None)
    assert "isn't installed" in ai_problems(GEMINI, ())[0]
    assert not pretend.calls


def test_its_models_say_their_effort() -> None:
    team = CREWS[GEMINI]
    for role in (team.planner, *team.team, team.lens_reviewer):
        assert role.model.startswith("gemini-") and role.model.endswith(f"-{role.effort}")
    assert team.coder.model not in {team.enforcer.model, team.code_reviewer.model}


@pytest.mark.parametrize("wanted,model,effort", [
    ("gemini-4-neon:low", "gemini-4-neon-low", "low"),
    ("gemini-4-neon-low", "gemini-4-neon-low", "low"),
    ("gemini-4-neon-low:high", "gemini-4-neon-high", "high"),
    ("gemini-4-neon", "gemini-4-neon-medium", "medium"),
])
def test_a_changed_model_says_its_effort_too(wanted: str, model: str, effort: str) -> None:
    coder = crew(GEMINI, f"coder={wanted}").coder
    assert (coder.model, coder.effort) == (model, effort)
