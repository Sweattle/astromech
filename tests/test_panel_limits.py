"""Asking a tool for the limits, when the tool hangs. test_panel.py has what they answer."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from astromech.panel import limits

# Starts a second process, which holds the output open and changes a file later.
_HANGS = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", '''
import pathlib, sys, time
time.sleep(5)
pathlib.Path(sys.argv[1]).write_text("x")
time.sleep(25)
''', sys.argv[1]])
{then}
"""


def _tool(folder: Path, then: str) -> list[str]:
    """A tool behind a .cmd file, as npm installs one."""
    script = folder / "tool.py"
    script.write_text(_HANGS.format(then=then), encoding="utf-8")
    changed = folder / "changed.txt"
    line = f'"{sys.executable}" "{script}" "{changed}"\n'
    tool = folder / ("tool.cmd" if os.name == "nt" else "tool")
    tool.write_text(f"@{line}" if os.name == "nt" else f"#!/bin/sh\n{line}exit\n")
    tool.chmod(0o755)
    return [str(tool)]


@pytest.mark.io
@pytest.mark.parametrize("ask", [limits.ask_claude, limits.ask_grok, limits.ask_gemini])
def test_a_tool_that_hangs_is_ended_with_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ask: Callable[[Sequence[str]], list[limits.Limit]],
) -> None:
    monkeypatch.setattr(limits, "_WAIT_SECONDS", 1)
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):  # `Limits` takes it for no answer
        ask(_tool(tmp_path, "time.sleep(30)"))
    assert time.monotonic() - began < 5
    time.sleep(max(0.0, began + 8 - time.monotonic()))
    assert not (tmp_path / "changed.txt").exists()


@pytest.mark.io
def test_codexs_server_is_ended_with_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits, "_WAIT_SECONDS", 1)
    began = time.monotonic()
    assert limits.ask_codex(_tool(tmp_path, "time.sleep(30)")) == []
    assert time.monotonic() - began < 5


@pytest.mark.io
def test_an_answer_counts_though_something_is_left_running(tmp_path: Path) -> None:
    answer = '{"period": "weekly", "status": "ok", "usedPercent": 7}'
    began = time.monotonic()
    said = limits.ask_grok(_tool(tmp_path, f"print({answer!r})"))
    assert said == [{"name": "Week", "used": 7, "resets": None}]
    time.sleep(max(0.0, began + 8 - time.monotonic()))
    assert not (tmp_path / "changed.txt").exists()
