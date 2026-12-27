"""The team with Grok doing the work, with a pretend Grok."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from astromech import processtree
from astromech.operations import PreIssuanceFailure
from astromech.panel.limits import find_grok
from samples.cli.bounded_team import agent, grok
from samples.cli.bounded_team.agent import GROK, AgentStopped, NoAnswer, Role, as_typed
from samples.cli.bounded_team.roles import CREWS, ROLE_MODELS, approved_role, crew, terms
from samples.cli.bounded_team.runlog import RunLog, Speaker
from samples.cli.bounded_team.setupcheck import ai_problems
from samples.cli.bounded_team.vendors import ask
from tests.test_bounded_team_build import (
    DONE, FILE, GOOD_CODE, MET, PASS, REJECT, WAITING, BuildRun,
)
from tests.test_bounded_team_contract import GOOD, Bench

# Prints what the real one did, and the next reply in its folder. It always exits with 0
# once it has started work, as the real one does.
_PRETEND_GROK = """
import json, os, pathlib, sys
folder = pathlib.Path(sys.argv[1])
if sys.argv[2:] == ["models"]:
    if (folder / "no-answer").exists():
        sys.exit("error sending request")
    if (folder / "signed-out").exists():
        print("You are not authenticated.\\n\\nDefault model: default\\n\\nAvailable models:")
        print("  * default (default)")
        sys.exit()
    print("You are logged in with example.com.\\n\\nDefault model: grok-4.7\\n\\nAvailable models:")
    print("  - default\\n  * grok-4.7 (default)")
    if not (folder / "no-older-model").exists():
        print("  - grok-4.6")
    sys.exit()
number = len(list(folder.glob("prompt-*")))
(folder / f"prompt-{number}").write_bytes(sys.stdin.buffer.read())
(folder / f"arguments-{number}").write_text(json.dumps(sys.argv[2:]), encoding="utf-8")
(folder / f"environment-{number}").write_text(json.dumps(dict(os.environ)), encoding="utf-8")
print("warning: sandbox could not be applied: this build has no sandbox enforcement for this "
      "platform.", file=sys.stderr)
reply = folder / f"reply-{number}"
if not reply.exists():
    sys.exit("Error: no reply left")
reply = json.loads(reply.read_text(encoding="utf-8"))
tools = sys.argv[sys.argv.index("--tools") + 1].split(",")
model = sys.argv[sys.argv.index("--model") + 1]
print(json.dumps({"type": "system", "subtype": "init", "model": model,
                  "permissionMode": "dontAsk", "tools": [*tools, "glob"], "mcp_servers": [],
                  **reply["init"]}), flush=True)
for name, content in reply["changes"].items():
    pathlib.Path(name).write_text(content, encoding="utf-8")
for event in reply["events"]:
    if event["type"] == "assistant":
        event["message"]["model"] = reply["model"] or model
    print(json.dumps(event), flush=True)
if reply["says"]:
    print(reply["says"], file=sys.stderr)
"""


def _assistant(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "assistant", "message": {"role": "assistant", "content": content}}


def _tool(name: str, **details: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": "call-1", "name": name, "input": details}


def _result(**changes: Any) -> dict[str, Any]:
    return {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 5373,
            "stop_reason": "end_turn", "total_cost_usd": 0.0,
            "usage": {"input_tokens": 1000, "output_tokens": 100,
                      "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 0},
            **changes}


CANCELLED = _result(subtype="error_during_execution", is_error=True, stop_reason="cancelled",
                    errors=["cancelled"])


class PretendGrok:
    def __init__(self, folder: Path) -> None:
        self._folder = folder / "pretend-grok"
        self._folder.mkdir()
        script = self._folder / "grok.py"
        script.write_text(_PRETEND_GROK, encoding="utf-8")
        self.command = (sys.executable, str(script), str(self._folder))
        self._lined_up = 0

    def reply(self, *events: dict[str, Any], changes: dict[str, str] | None = None,
              init: dict[str, Any] | None = None, model: str = "", says: str = "") -> None:
        (self._folder / f"reply-{self._lined_up}").write_text(json.dumps({
            "events": events, "changes": changes or {}, "init": init or {}, "model": model,
            "says": says}), encoding="utf-8")
        self._lined_up += 1

    def answer(self, answer: Any, *before: dict[str, Any], first: str = "", last: str = "",
               tokens: int = 1000, **more: Any) -> None:
        """A finished call. `first` and `last` go round the answer in its last message."""
        said = f"{first}{json.dumps(answer)}{last}"
        self.reply(*before, _assistant({"type": "text", "text": said}), _result(
            result=said, usage={**_result()["usage"], "input_tokens": tokens}), **more)

    def note(self, name: str) -> None:
        (self._folder / name).touch()

    def take_back(self, name: str) -> None:
        (self._folder / name).unlink()

    def skip_a_reply(self) -> None:
        """For a call that was made with none lined up."""
        self._lined_up += 1

    def _saved(self, what: str) -> list[Any]:
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in sorted(self._folder.glob(f"{what}-*"))]

    @property
    def calls(self) -> list[list[str]]:
        return self._saved("arguments")

    @property
    def environments(self) -> list[dict[str, str]]:
        return self._saved("environment")

    @property
    def prompts(self) -> list[str]:
        return [path.read_text(encoding="utf-8")
                for path in sorted(self._folder.glob("prompt-*"))]


@pytest.fixture
def pretend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PretendGrok:
    made = PretendGrok(tmp_path)
    monkeypatch.setattr(grok, "find", lambda: made.command)
    return made


@pytest.fixture
def run(tmp_path: Path, pretend: PretendGrok) -> BuildRun:
    started = BuildRun(tmp_path)
    started.contract |= terms("plan-1", str(tmp_path / "original"), "main", GROK)
    started.lock()
    return started


class GrokBench(Bench):
    @property
    def parameters(self) -> dict[str, str]:
        return {**super().parameters, "models": GROK}


def _after(call: list[str], option: str) -> list[str]:
    """Every value the option was given."""
    return [value for name, value in zip(call, call[1:]) if name == option]


@pytest.mark.io
def test_the_choice_goes_in_the_contract_with_what_to_know_about_it(
    tmp_path: Path, pretend: PretendGrok,
) -> None:
    bench = GrokBench(tmp_path)
    pretend.answer(GOOD)
    bench.run()
    saved = json.loads((bench.state / "plan-1.contract.json").read_text(encoding="utf-8"))
    assert saved["models"] == "Grok"
    assert saved["planner"] == "Planner, grok-4.7, high effort"
    assert approved_role(saved, Speaker.CODER) == CREWS[GROK].coder
    readable = (bench.state / "plan-1.contract.md").read_text(encoding="utf-8")
    for part in ("- Coder: grok-4.6, medium effort, up to 30 minutes a call. "
                 "Tools: Read, Grep, Glob, Edit, Write",
                 "- Enforcer: grok-4.7, high effort, up to 15 minutes a call. "
                 "Tools: Read, Grep, Glob\n",
                 "They have only the tools listed", "no operating-system sandbox",
                 "can read files outside the work copy", "Grok doesn't say what it cost",
                 "at 3 strikes, or once it has used 1,500,000 tokens"):
        assert part in readable
    assert "$" not in readable and "Codex" not in readable


@pytest.mark.io
def test_a_good_job_is_built(run: BuildRun, pretend: PretendGrok) -> None:
    pretend.answer(
        {"summary": "Done", "conflict": ""},
        _assistant({"type": "thinking", "thinking": "Hm", "signature": ""},
                   {"type": "text", "text": "x should be 2, so I am changing it."},
                   _tool("search_replace", file_path=str(run.work / FILE),
                         old_string="x = 1", new_string="x = 2")),
        changes=GOOD_CODE)
    pretend.answer({**PASS, "requirements": [MET]}, first="CHECKING: x is {2}\n")
    pretend.answer(PASS, first="```json\n", last="\n```")
    assert run.run() == DONE, run.printed

    for part in ("SAYS: x should be 2", f"EDIT: {FILE}", "  - x = 1", "  + x = 2",
                 "CHECKING: x is {2}",
                 "Tokens for the Coder (grok-4.6), attempt 1: normal input 1000, "
                 "cache writes 0, cache reads 5000, output 100"):
        assert part in run.log
    assert run.record["tokens"] == 3300
    assert run.record["dollars"] == 0 and "$" not in run.log


@pytest.mark.io
def test_only_the_coder_gets_tools_that_write_and_only_for_the_work_copy(
    run: BuildRun, pretend: PretendGrok,
) -> None:
    pretend.answer({"summary": "Done", "conflict": ""}, changes=GOOD_CODE)
    pretend.answer({**PASS, "requirements": [MET]})
    pretend.answer(PASS)
    assert run.run() == DONE, run.printed

    coder, *reviewers = pretend.calls
    assert _after(coder, "--model") == ["grok-4.6"]
    assert _after(coder, "--tools") == ["grep,list_dir,read_file,search_replace,write"]
    assert _after(coder, "--allow") == ["Edit(./**)", f"Edit({run.work.as_posix()}/**)"]
    assert "Edit(**/.git/**)" in _after(coder, "--deny")
    assert len(reviewers) == 2
    for call in reviewers:
        assert _after(call, "--model") == ["grok-4.7"]
        assert _after(call, "--tools") == ["grep,list_dir,read_file"]
        assert _after(call, "--allow") == []
        assert {"Edit", "Write"} <= set(_after(call, "--deny"))
    for call, prompt in zip(pretend.calls, pretend.prompts):
        assert _after(call, "--permission-mode") == ["dontAsk"]
        assert {"Bash", "WebFetch", "MCPTool", "Agent"} <= set(_after(call, "--deny"))
        assert not any("Make x 2" in part for part in call)
        assert "Make x 2" in prompt and '"additionalProperties": false' in prompt


def test_every_reviewer_only_reads() -> None:
    team = CREWS[GROK]
    for role in (team.planner, team.enforcer, team.code_reviewer, team.release_manager,
                 team.lens_reviewer):
        assert role.tools == ("Read", "Grep", "Glob")


def _ask(folder: Path, role: Role = CREWS[GROK].enforcer) -> dict[str, Any]:
    return ask(role, "Hello", {"type": "object"}, folder=folder,
               log=RunLog(folder / "run.log"))


@pytest.mark.io
def test_it_does_not_see_this_persons_own_setup(
    tmp_path: Path, pretend: PretendGrok, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROK_HOME", "where the sign-in is")
    monkeypatch.setenv("GROK_SANDBOX", "off")
    monkeypatch.setenv("GROK_FOLDER_TRUST", "0")
    monkeypatch.setenv("XAI_API_KEY", "pretend")
    pretend.answer({"a": 1})
    assert _ask(tmp_path) == {"a": 1}
    [seen] = pretend.environments
    assert seen["GROK_HOME"] == "where the sign-in is"
    assert "GROK_SANDBOX" not in seen and "XAI_API_KEY" not in seen
    assert seen["GROK_FOLDER_TRUST"] == "1"
    home = seen["USERPROFILE" if os.name == "nt" else "HOME"]
    assert Path(home) != Path.home()
    assert seen["TEMP"] == seen["TMP"] == seen["TMPDIR"] != os.environ.get("TEMP")
    assert not Path(home).exists()  # gone with the call


@pytest.mark.io
def test_an_answer_that_is_not_in_the_format_is_asked_for_again(
    run: BuildRun, pretend: PretendGrok,
) -> None:
    pretend.answer("Done!")
    pretend.answer({"summary": "Done"})
    pretend.answer({"summary": "Done", "conflict": ""}, changes=GOOD_CODE)
    pretend.answer({**PASS, "requirements": [MET]})
    pretend.answer(PASS)
    assert run.run() == DONE, run.printed
    assert run.record["retries_used"] == 2
    assert "there was no answer in the format asked for" in pretend.prompts[1]
    assert "part of the answer is missing" in pretend.prompts[2]


@pytest.mark.io
def test_a_cancelled_call_stops_though_it_exits_with_0(
    run: BuildRun, pretend: PretendGrok,
) -> None:
    pretend.reply(_assistant({"type": "text", "text": "I'll start."}), CANCELLED,
                  says="permission required: Edit a.py was not run")
    run.run()
    assert "the Coder stopped: cancelled: permission required: Edit a.py" in run.log
    assert run.record["tokens"] == 1100  # it used them all the same
    assert len(pretend.calls) == 1


@pytest.mark.io
def test_an_answer_that_was_cut_short_stops(tmp_path: Path, pretend: PretendGrok) -> None:
    pretend.reply(_assistant({"type": "text", "text": "{}"}),
                  _result(result="{}", stop_reason="max_tokens"))
    with pytest.raises(AgentStopped, match="stopped: max_tokens"):
        _ask(tmp_path)


@pytest.mark.io
def test_a_call_that_never_finishes_its_work_stops(tmp_path: Path, pretend: PretendGrok) -> None:
    with pytest.raises(AgentStopped, match="without reporting back: Error: no reply left"):
        _ask(tmp_path)
    pretend.reply()  # the call above had none
    pretend.reply()
    with pytest.raises(AgentStopped, match="without reporting back: it gave no reason"):
        _ask(tmp_path)


@pytest.mark.parametrize(("init", "message"), [
    ({"tools": ["read_file", "grep", "list_dir", "run_terminal_command"]},
     "wrong tools: check run_terminal_command"),
    ({"tools": ["read_file", "grep", "list_dir", "glob", "write"]}, "wrong tools: check write"),
    # It didn't know a name, so that one is missing.
    ({"tools": ["read_file", "list_dir", "glob"]}, "wrong tools: check grep"),
    ({"tools": None}, "wrong tools"),
    ({"mcp_servers": [{"name": "docs", "status": "pending"}]}, "MCP servers: turn off docs in"),
    ({"subtype": "other"}, "nothing shows which tools"),
])
@pytest.mark.io
def test_the_wrong_tools_stop_it(
    tmp_path: Path, pretend: PretendGrok, init: dict[str, Any], message: str,
) -> None:
    pretend.answer({"a": 1}, init=init)
    with pytest.raises(AgentStopped, match=message):
        _ask(tmp_path)


@pytest.mark.io
def test_using_a_tool_it_was_not_listed_as_having_stops_it(
    tmp_path: Path, pretend: PretendGrok,
) -> None:
    pretend.answer({"a": 1}, _assistant(_tool("search_docs", query="x")))
    with pytest.raises(AgentStopped, match="used a tool it shouldn't have: search_docs"):
        _ask(tmp_path)


@pytest.mark.io
def test_another_model_answering_stops_it(tmp_path: Path, pretend: PretendGrok) -> None:
    pretend.answer({"a": 1}, model="grok-other")
    with pytest.raises(AgentStopped, match="asked for grok-4.7 but grok-other answered"):
        _ask(tmp_path)


@pytest.mark.io
def test_it_asks_once_it_has_used_the_tokens(run: BuildRun, pretend: PretendGrok) -> None:
    pretend.answer({"summary": "Done", "conflict": ""}, changes=GOOD_CODE, tokens=1_500_000)
    pretend.answer({**REJECT, "requirements": [MET]})
    assert run.run() == WAITING, run.printed
    assert "it has used 1,501,200 tokens" in run.log


@pytest.mark.io
def test_grok_must_be_installed_and_signed_in(
    pretend: PretendGrok, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ai_problems(GROK, ("no such claude",)) == []  # Claude isn't needed for it
    pretend.note("signed-out")
    assert "Grok is signed out" in ai_problems(GROK, ())[0]
    pretend.note("no-answer")  # that isn't a no, so the panel is told nothing is known
    assert "could not check whether Grok is signed in" in ai_problems(GROK, ())[0]
    with pytest.raises(NoAnswer):
        grok.not_ready()
    assert grok.unknown_models(["grok-4.7"]) == []
    monkeypatch.setattr(grok, "find", lambda: None)
    assert "isn't installed" in ai_problems(GROK, ())[0]
    assert not pretend.calls


@pytest.mark.io
def test_a_model_grok_does_not_have_stops_the_run_before_it_costs_anything(
    pretend: PretendGrok,
) -> None:
    team = CREWS[GROK]
    wanted = [role.model for role in (team.planner, *team.team)]
    assert grok.unknown_models(wanted) == []
    pretend.note("no-older-model")
    [problem] = grok.unknown_models(wanted)
    assert "no model called grok-4.6" in problem
    assert not pretend.calls


@pytest.mark.io
@pytest.mark.parametrize(("note", "problem"), [
    ("signed-out", "Grok is signed out"), ("no-older-model", "no model called grok-4.6")])
def test_build_checks_the_ai_before_its_first_call(
    run: BuildRun, pretend: PretendGrok, note: str, problem: str,
) -> None:
    pretend.note(note)
    run.run()
    assert problem in run.log and not pretend.calls
    pretend.take_back(note)
    pretend.answer({"summary": "Done", "conflict": ""}, changes=GOOD_CODE)
    pretend.answer({**PASS, "requirements": [MET]})
    pretend.answer(PASS)
    assert run.run() == DONE, run.printed  # the same run


@pytest.mark.io
def test_a_build_that_carries_on_checks_the_ai_again_but_not_at_every_call(
    run: BuildRun, pretend: PretendGrok, monkeypatch: pytest.MonkeyPatch,
) -> None:
    looks: list[str] = []
    real = grok.not_ready

    def look() -> str:
        looks.append("look")
        return real()

    monkeypatch.setattr(grok, "not_ready", look)
    pretend.answer({"summary": "Done", "conflict": ""}, changes=GOOD_CODE)
    run.run()  # stops after the Coder: no reviewer has a reply lined up
    assert len(looks) == 1 and len(pretend.calls) == 2
    pretend.note("signed-out")
    run.run()
    assert "Grok is signed out" in run.log and len(pretend.calls) == 2
    pretend.take_back("signed-out")
    pretend.skip_a_reply()
    pretend.answer({**PASS, "requirements": [MET]})
    pretend.answer(PASS)
    assert run.run() == DONE, run.printed
    assert len(looks) == 3


@pytest.mark.io
def test_a_tool_that_hangs_is_ended_with_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent, "_ANSWER_SECONDS", 2)
    tool = tmp_path / ("slow.cmd" if os.name == "nt" else "slow")
    line = f'"{sys.executable}" -c "import time; time.sleep(30)"\n'
    tool.write_text(f"@{line}" if os.name == "nt" else f"#!/bin/sh\n{line}exit\n")
    tool.chmod(0o755)
    began = time.monotonic()
    assert agent.ask_tool([str(tool)], dict(os.environ)) is None
    assert time.monotonic() - began < 20 and not processtree._asked


def test_a_tool_on_the_path_is_named_without_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = tmp_path / ("grok.exe" if os.name == "nt" else "grok")
    tool.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    assert as_typed([str(tool)]).strip('"') == str(tool)
    monkeypatch.setenv("PATH", str(tmp_path))
    found = find_grok()
    assert found is not None and as_typed(found) == "grok"


def test_grok_is_looked_for_where_its_installer_puts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert find_grok() is None
    place = tmp_path / ".grok" / "bin" / ("grok.exe" if os.name == "nt" else "grok")
    place.parent.mkdir(parents=True)
    place.write_text("", encoding="utf-8")
    place.chmod(0o755)
    found = find_grok()
    assert found is not None and Path(found[0].lower()) == Path(str(place).lower())


def test_an_ai_nobody_knows_is_refused(tmp_path: Path) -> None:
    [problem] = ai_problems("Other", ("no such claude",))
    assert "no AI called Other: pick ClaudeCode or Codex or Grok" in problem
    with pytest.raises(PreIssuanceFailure, match="Grok or Gemini, not Other"):
        crew("Other")
    contract = {**terms("plan-1", "a", "main"), "models": "Other"}
    with pytest.raises(AgentStopped, match="no AI called Other"):
        _ask(tmp_path, approved_role(contract, Speaker.CODER))


def test_groks_models_cannot_be_set_yet() -> None:
    assert not [one.name for one in ROLE_MODELS if one.name.startswith("grok-")]
    assert crew(GROK, {"claude-coder": "claude-mine"}) == CREWS[GROK]
