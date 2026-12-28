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
