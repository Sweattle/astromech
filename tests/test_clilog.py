"""Each CLI's own stream: kept apart from the log, for the latest job only."""

from __future__ import annotations

import json
from pathlib import Path

from astromech.scomp import read_news
from samples.cli.bounded_team.clilog import forget_older, keeping, readable
from samples.cli.bounded_team.runlog import RunLog, Speaker


def test_cli_lines_go_to_their_own_file_and_still_reach_the_caller(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "run-1.log")
    seen: list[str] = []
    keep = keeping(log, Speaker.CODER, "codex", seen.append)
    line = json.dumps({"type": "item.completed", "item": {
        "type": "command_execution", "command": "git status", "aggregated_output": "clean",
        "exit_code": 0}})

    keep(line)

    assert seen == [line]
    assert not log.path.exists()
    lines = read_news(tmp_path / "run-1.codex.cli", 0).lines
    assert [(one.who, one.text) for one in lines] == [("Coder", "$ git status"), ("Coder", "clean")]


def test_claude_messages_are_readable() -> None:
    line = json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Reading it."},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]}})

    assert readable(line) == "Reading it.\n> Read\n  file_path: a.py"


def test_copilot_messages_and_file_tools_are_readable() -> None:
    assert readable(json.dumps({"type": "assistant.message", "data": {
        "content": "Changing the starting value."}})) == "Changing the starting value."
    assert readable(json.dumps({"type": "tool.execution_start", "data": {
        "toolName": "view", "arguments": {"path": "cli.py"}}})) == '> view\n{"path": "cli.py"}'
    assert readable(json.dumps({"type": "tool.execution_complete", "data": {
        "success": False, "error": {"message": "refused"}}})) == 'FAILED {"message": "refused"}'


def test_a_line_it_does_not_know_is_kept_as_it_came() -> None:
    assert readable('{"type": "something-new", "n": 1}\n') == '{"type": "something-new", "n": 1}'
    assert readable("not JSON\n") == "not JSON"


def _gemini(step_type: str, state: str, **more: object) -> str:
    return json.dumps({"event": "step_update", "step_update": {
        "step_type": step_type, "state": state, **more}})


def _entries(path: Path) -> list[str]:
    return [one.text for one in read_news(path, 0).lines]


def test_geminis_pieces_are_shown_once_when_done(tmp_path: Path) -> None:
    seen: list[str] = []
    keep = keeping(RunLog(tmp_path / "run-1.log"), Speaker.CODER, "gemini", seen.append)
    lines = [
        '{"event": "step_update", "step_update": {"step_type": "agent_response", '
        '"state": "ACTIVE", "text_delta": "CHECKING: the tests "}}',
        '{"event": "step_update", "step_update": {"step_type": "agent_response", '
        '"state": "DONE", "text_delta": "are met."}}',
    ]

    for line in lines:
        keep(line)
    keep.finish()

    assert seen == lines
    assert _entries(tmp_path / "run-1.gemini.cli") == ["CHECKING: the tests are met."]


def test_geminis_tools_are_readable() -> None:
    info = {"parameters": {"Path": "a.py", "Line": 2}}
    failed = {**info, "error": {"message": "refused"}}

    assert readable(_gemini("tool", "ACTIVE", tool_name="view_file", tool_info=info)) == ""
    assert readable(_gemini("tool", "DONE", tool_name="view_file", tool_info=info)) == (
        "> view_file\n  Path: a.py\n  Line: 2")
    for tool_info in (failed, {**info, "error": "refused"}):
        assert readable(_gemini("tool", "ERROR", tool_name="view_file", tool_info=tool_info)) == (
            "> view_file\n  Path: a.py\n  Line: 2\nFAILED refused")


def test_gemini_lines_it_does_not_know_are_kept_as_they_came(tmp_path: Path) -> None:
    lines = [
        '{"event": "init", "init": {"model": "m"}}',
        '{"event": "result", "result": {"status": "SUCCESS"}}',
        _gemini("something_new", "DONE"),
        _gemini("agent_response", "PAUSED", text_delta="a"),
        _gemini("agent_response", "ACTIVE"),
        _gemini("agent_response", "DONE", text_delta=5),
        _gemini("tool", "PAUSED"),
        _gemini("tool", "DONE", tool_name="view_file"),
        _gemini("tool", "DONE", tool_name="view_file", tool_info={"parameters": "a.py"}),
        _gemini("tool", "ERROR", tool_name="view_file", tool_info={"parameters": {}}),
        '{"event": "step_update", "step_update": "?"}',
        "not JSON",
    ]
    keep = keeping(RunLog(tmp_path / "run-1.log"), Speaker.CODER, "gemini", lambda line: None)

    for line in lines:
        keep(line + "\n")
    keep.finish()

    assert _entries(tmp_path / "run-1.gemini.cli") == lines


def test_gemini_text_never_done_is_kept_when_the_call_ends(tmp_path: Path) -> None:
    keep = keeping(RunLog(tmp_path / "run-1.log"), Speaker.CODER, "gemini", lambda line: None)
    keep(_gemini("agent_response", "ACTIVE", text_delta="Half "))
    keep(_gemini("agent_response", "ACTIVE", text_delta="a sentence"))
    assert _entries(tmp_path / "run-1.gemini.cli") == []

    keep.finish()

    assert _entries(tmp_path / "run-1.gemini.cli") == ["Half a sentence"]


def test_two_gemini_calls_never_get_each_others_text(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "run-1.log")
    first = keeping(log, Speaker.CODER, "gemini", lambda line: None)
    second = keeping(log, Speaker.CODER, "gemini", lambda line: None)

    first(_gemini("agent_response", "ACTIVE", text_delta="One "))
    second(_gemini("agent_response", "ACTIVE", text_delta="Two "))
    first(_gemini("agent_response", "DONE", text_delta="first."))
    second(_gemini("agent_response", "DONE", text_delta="second."))

    assert _entries(tmp_path / "run-1.gemini.cli") == ["One first.", "Two second."]


def test_a_file_that_cannot_be_written_never_stops_the_run(tmp_path: Path) -> None:
    (tmp_path / "run-1.codex.cli").mkdir()
    seen: list[str] = []

    keeping(RunLog(tmp_path / "run-1.log"), Speaker.CODER, "codex", seen.append)("hello")

    assert seen == ["hello"]


def test_only_the_latest_job_keeps_its_cli_files(tmp_path: Path) -> None:
    for name in ("old.codex.cli", "new.codex.cli", "old.log"):
        (tmp_path / name).write_text("x", encoding="utf-8")

    forget_older(tmp_path, "new")

    assert sorted(file.name for file in tmp_path.iterdir()) == ["new.codex.cli", "old.log"]
