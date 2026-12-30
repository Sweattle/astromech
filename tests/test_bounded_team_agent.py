"""Starting one agent, and ending all of it however the call ends."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from samples.cli.bounded_team.agent import (
    CLAUDE_CODE, AgentStopped, NoAnswer, clean_environment, not_ready, run_agent, unsafe_for_cmd,
)
from samples.cli.bounded_team.roles import CREWS, SPLICE
from samples.cli.bounded_team.runlog import RunLog
from samples.cli.bounded_team.vendors import VENDORS, ask
from tests.bounded_team import PYTHON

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


# Ends at once, and leaves a second process that changes a file a little later.
_LEAVES_ANOTHER = """
import subprocess, sys
subprocess.Popen([sys.executable, "-c", '''
import pathlib, time
time.sleep(4)
pathlib.Path("changed.txt").write_text("x")
''']{quiet})
print("done", flush=True)
"""


@pytest.mark.io
@pytest.mark.parametrize("quiet", [
    "", ", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"], ids=["noisy", "silent"])
def test_what_an_agent_leaves_running_is_ended_too(tmp_path: Path, quiet: str) -> None:
    lines: list[str] = []
    began = time.monotonic()
    run_agent([sys.executable, "-c", _LEAVES_ANOTHER.format(quiet=quiet)], "",
              replace(_ROLE, minutes=1), tmp_path, lines.append, clean_environment())
    assert lines == ["done\n"]  # what it said still counts
    assert time.monotonic() - began < 4
    time.sleep(max(0.0, began + 6 - time.monotonic()))
    assert not (tmp_path / "changed.txt").exists()


# Astromech with an agent at work: on its main thread, or on others as Lens Temper has them.
_ASTROMECH = """
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from astromech.processtree import StopSignals
from samples.cli.bounded_team.agent import CLAUDE_CODE, clean_environment, run_agent, wait_for
from samples.cli.bounded_team.roles import CREWS

role, folder = replace(CREWS[CLAUDE_CODE].planner, minutes=1), Path(sys.argv[1])
agent = "import os, time; open('pid', 'w').write(str(os.getpid())); time.sleep(60)"

def go():
    run_agent([sys.executable, "-c", agent], "", role, folder, print, clean_environment())

if sys.argv[2] == "main":
    go()
else:
    with StopSignals() as signals, ThreadPoolExecutor() as pool:
        wait_for([pool.submit(go)], signals)
"""


@pytest.mark.io
@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM", "SIGINT"])
@pytest.mark.parametrize("thread", ["main", "other"])
def test_ending_astromech_ends_the_agent(tmp_path: Path, name: str, thread: str) -> None:
    root = Path(__file__).parent.parent
    main = subprocess.Popen(
        [sys.executable, "-c", _ASTROMECH, str(tmp_path), thread],
        env={**os.environ, "PYTHONPATH": f"{root / 'src'}{os.pathsep}{root}"})
    try:
        give_up = time.monotonic() + 30
        while not (tmp_path / "pid").exists() or not (tmp_path / "pid").read_text():
            assert time.monotonic() < give_up and main.poll() is None
            time.sleep(0.05)
        main.send_signal(getattr(signal, name))
        assert main.wait(timeout=20) != 0
    finally:
        main.kill()
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.io
@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_signals_are_as_they_were_after_a_call(tmp_path: Path) -> None:
    numbers = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP")]
    before = [signal.getsignal(number) for number in numbers]
    run_agent([sys.executable, "-c", ""], "", _ROLE, tmp_path, print, clean_environment())
    assert [signal.getsignal(number) for number in numbers] == before


# Says it is signed in, or answers with the arguments and the prompt it was given.
_CLAUDE = """
import json, sys
if "auth" in sys.argv:
    sys.exit(print('{"loggedIn": true}'))
print(json.dumps({"type": "assistant", "message": {"model": "MODEL", "content": []}}))
print(json.dumps({"type": "result", "structured_output": {
    "arguments": sys.argv[1:], "prompt": sys.stdin.read()}}))
"""


@pytest.mark.io
@pytest.mark.skipif(os.name != "nt", reason="npm installs a .cmd file on Windows only")
def test_claude_can_be_a_cmd_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "claude.py").write_text(_CLAUDE.replace("MODEL", _ROLE.model))
    python = " ".join(f'"{part}"' for part in PYTHON)
    (tmp_path / "claude.cmd").write_text(f'@{python} "%~dp0claude.py" %*\n')
    monkeypatch.setenv("PATH", str(tmp_path))
    assert not_ready() == ""
    wanted = {"type": "object", "required": ["a b", "c"]}
    said = ask(_ROLE, 'Is "5 > 3 & %PATH%" true?', wanted, folder=tmp_path,
               log=RunLog(tmp_path / "log"))
    arguments = said["arguments"]
    assert json.loads(arguments[arguments.index("--json-schema") + 1]) == wanted
    assert '"5 > 3 & %PATH%"' in said["prompt"]


@pytest.mark.io
def test_a_claude_that_cannot_start_is_not_blamed_on_the_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = tmp_path / ("claude.exe" if os.name == "nt" else "claude")
    broken.write_text("#!/no/such/program\n")
    broken.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    problem = not_ready()
    assert "could not start" in problem and "network" not in problem
    with pytest.raises(NoAnswer, match="network"):  # this one starts, but says nothing
        not_ready((sys.executable, "-c", ""))


@pytest.mark.skipif(os.name != "nt", reason=".cmd files")
def test_a_cmd_file_is_never_given_what_it_would_misread(tmp_path: Path) -> None:
    schema = json.dumps({"type": "object", "properties": {"a b": {"type": "string"}}})
    assert not unsafe_for_cmd(["x.cmd", schema, "a & b", "Edit(./**)", ""])  # `a & b` is quoted
    for argument in ("a&b", "a|b", "a>b", "a^b", "a ^ b", "%PATH%", "a b\nc", 'a"b', 'a" & b'):
        assert "x.cmd is a .cmd file" in unsafe_for_cmd(["x.cmd", argument])
        assert not unsafe_for_cmd(["x.exe", argument])
    with pytest.raises(AgentStopped, match="could not start the Planner: x.cmd is a .cmd"):
        run_agent(["x.cmd", "a&b"], "", _ROLE, tmp_path, print, clean_environment())


def test_every_ai_with_a_crew_is_in_the_table() -> None:
    assert [*VENDORS, SPLICE] == list(CREWS)
