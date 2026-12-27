"""The time limit on one call to an agent."""

from __future__ import annotations

import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from samples.cli.bounded_team.agent import CLAUDE_CODE, AgentStopped, clean_environment, run_agent
from samples.cli.bounded_team.roles import CREWS

_ROLE = replace(CREWS[CLAUDE_CODE].planner, minutes=0.05)  # 3 seconds

# Starts a second process, which says it is there and then changes a file.
_STARTS_ANOTHER = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", '''
import pathlib, time
print("started", flush=True)
time.sleep(5)
pathlib.Path("changed.txt").write_text("x")
'''])
time.sleep(60)
"""


@pytest.mark.io
def test_the_time_limit_ends_everything_the_agent_started(tmp_path: Path) -> None:
    lines: list[str] = []
    began = time.monotonic()
    with pytest.raises(AgentStopped, match="ran past its 0.05 minutes"):
        run_agent([sys.executable, "-c", _STARTS_ANOTHER], "", _ROLE, tmp_path,
                  lines.append, clean_environment())
    assert lines == ["started\n"]
    time.sleep(max(0.0, began + 8 - time.monotonic()))
    assert not (tmp_path / "changed.txt").exists()


@pytest.mark.io
def test_what_arrives_after_the_time_limit_is_ignored(tmp_path: Path) -> None:
    lines: list[str] = []

    def slow(line: str) -> None:
        lines.append(line)
        time.sleep(3.5)

    with pytest.raises(AgentStopped, match="ran past"):
        run_agent([sys.executable, "-c", "print('one'); print('two')"], "", _ROLE, tmp_path,
                  slow, clean_environment())
    assert lines == ["one\n"]
