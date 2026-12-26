"""What an agent does, as lines in the bounded team's live log."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from samples.cli.bounded_team.agentlog import AgentLog
from samples.cli.bounded_team.runlog import RunLog, Speaker

LINE = re.compile(r'<!\[LOG\[(.*?)\]LOG\]!>.* component="([^"]+)" context="" type="(\d)"')


class Watched:
    """An agent's log, and a way to read back what it shows."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder / "work"
        self.path = folder / "build-1.log"
        self.agent = AgentLog(RunLog(self.path), Speaker.CODER, self.folder)

    def add(self, event: Any) -> None:
        self.agent.add(json.dumps(event))

    def use(self, tool: str, **details: Any) -> None:
        self.add(_said({"type": "tool_use", "name": tool, "input": details}))

    def lines(self) -> list[tuple[str, str, str]]:
        """Every (who, level, message)."""
        if not self.path.exists():
            return []
        found = LINE.findall(self.path.read_text(encoding="utf-8"))
        return [(who, level, message) for message, who, level in found]

    def messages(self) -> list[str]:
        return [message for _, _, message in self.lines()]


def _said(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": list(blocks)}}


@pytest.fixture
def watched(tmp_path: Path) -> Watched:
    return Watched(tmp_path)


def test_what_it_says_about_a_change_is_shown_with_it(watched: Watched) -> None:
    watched.add(_said({"type": "text", "text": "I will start x at 1.\n"}))
    watched.use("Edit", file_path=str(watched.folder / "a.py"), old_string="x = 0",
                new_string="x = 1")
    assert watched.lines() == [
        ("Coder", "1", "SAYS: I will start x at 1."), ("Coder", "1", "EDIT: a.py"),
        ("Coder", "1", "  - x = 0"), ("Coder", "1", "  + x = 1")]


def test_an_agent_that_only_reads_says_what_it_is_checking(watched: Watched) -> None:
    watched.add(_said({"type": "text", "text": "Now the tests.\n**CHECKING: 0 is kept.**\n"}))
    watched.use("Read", file_path=str(watched.folder / "a.py"))
    watched.add(_said({"type": "text", "text": "CHECKING:"}))
    watched.add(_said({"type": "text", "text": "CHECKING: a\nCHECKING: b"}))
    assert watched.messages() == ["CHECKING: 0 is kept", "CHECKING: a", "CHECKING: b"]


def test_looking_around_is_not_shown(watched: Watched) -> None:
    watched.add(_said({"type": "text", "text": "I will read cli.py first."}))
    watched.use("Read", file_path=str(watched.folder / "src" / "cli.py"))
    watched.use("Grep", pattern="def approve", path=str(watched.folder))
    watched.use("Glob", pattern="**/*.py")
    watched.use("Write", file_path=str(watched.folder / "a.py"), content="x = 1\n")
    assert watched.messages() == ["WRITE: a.py", "  + x = 1"]


def test_a_file_outside_the_work_folder_is_shown_in_full(
    watched: Watched, tmp_path: Path,
) -> None:
    outside = str(tmp_path / "secret.txt")
    watched.use("Write", file_path=outside, content="")
    assert watched.messages() == [f"WRITE: {outside}"]


def test_an_edit_shows_only_the_lines_that_changed(watched: Watched) -> None:
    watched.use("Edit", file_path=str(watched.folder / "a.py"),
                old_string="def f():\n    x = 0\n    return x",
                new_string="def f():\n    x = 1\n\n    return x")
    assert watched.messages() == ["EDIT: a.py", "  -     x = 0", "  +     x = 1", "  + "]


def test_changed_lines_that_look_like_diff_marks_are_kept(watched: Watched) -> None:
    watched.use("Edit", file_path=str(watched.folder / "a.md"),
                old_string="-- old\n@@ one", new_string="++ new\n@@ two")
    assert watched.messages()[1:] == ["  - -- old", "  - @@ one", "  + ++ new", "  + @@ two"]


def test_a_new_file_shows_every_line(watched: Watched) -> None:
    watched.use("Write", file_path=str(watched.folder / "new.py"), content="a = 1\nb = 2\n")
    assert watched.messages() == ["WRITE: new.py", "  + a = 1", "  + b = 2"]


def test_a_failed_action_is_a_warning(watched: Watched) -> None:
    watched.add({"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": "String not found"}]}})
    assert watched.lines() == [("Coder", "2", "FAILED: String not found")]


def test_an_agent_that_stops_early_is_an_error(watched: Watched) -> None:
    watched.add({"type": "result", "is_error": True, "result": "Usage limit reached"})
    watched.add({"type": "result", "is_error": True, "subtype": "error_max_budget_usd"})
    assert watched.lines() == [
        ("Coder", "3", "STOPPED: Usage limit reached"),
        ("Coder", "3", "STOPPED: error_max_budget_usd"),
    ]


def test_things_with_nothing_to_show_are_left_out(watched: Watched) -> None:
    watched.agent.add("\n")
    watched.add({"type": "system", "subtype": "init"})
    watched.add(_said({"type": "thinking", "thinking": ""}))
    watched.use("StructuredOutput", verdict="PASS")
    watched.add({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "the whole file"}]}})
    watched.add({"type": "result", "is_error": False, "result": "done"})
    assert watched.lines() == []


@pytest.mark.parametrize("line", [
    "not json", "[]", "{}", "null", '{"type": "assistant"}',
    '{"type": "assistant", "message": {"content": [{"type": "tool_use", '
    '"name": "Edit", "input": {"file_path": "a.py"}}]}}',
])
def test_output_it_cannot_read_never_stops_the_run(watched: Watched, line: str) -> None:
    watched.agent.add(line)
    assert watched.lines()[-1] == (
        "Astromech", "2", "Could not read a line of output from the Coder")
