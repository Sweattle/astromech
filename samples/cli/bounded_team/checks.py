"""Runs the contract's checks: whatever commands the project tests itself with.

Take care here. Running the tests runs code the Coder just wrote, as you, on
your computer. Limiting the Coder's tools does nothing about that. So the tests
get a nearly empty environment, with no sign-in tokens and a throwaway home
folder. That lowers the risk. It is not a wall: only a separate Windows account
or a container would be.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from astromech.operations import PreIssuanceFailure

# All that is passed on. Anything not named here, such as a token, is left out.
_PASSED_ON = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "LANG", "LC_ALL", "USERNAME", "USER",
)
_LINES_KEPT = 60


def read_checks(text: str) -> list[list[str]]:
    """The commands in the `checks` parameter, which has a ; or a new line between them."""
    checks = []
    for command in re.split(r"[;\n]", text):
        words = shlex.shlex(command, posix=True)
        words.whitespace_split, words.commenters = True, ""
        words.escape = ""  # so a \ in a Windows path stays
        try:
            checks.append(list(words))
        except ValueError as error:
            raise PreIssuanceFailure(
                f"the check {command.strip()} has a quote that never ends") from error
    checks = [check for check in checks if check]
    if not checks:
        raise PreIssuanceFailure(
            "start a new run with --parameter checks=<the commands that test the project>")
    return checks


def check_problems(commands: Sequence[Sequence[str]], tools: str, work: Path) -> list[str]:
    """What stops the checks from being run, or trusted."""
    problems = []
    if tools and Path(tools).resolve().is_relative_to(work):
        problems.append("the tools folder is inside the work copy, where the agents could "
                        "change it: move it out")
    for program in dict.fromkeys(command[0] for command in commands):
        found = _find(program, tools)
        if not found:
            problems.append(f"there is no program called {program}: check the checks and "
                            "tools parameters")
        elif Path(found).is_relative_to(work):
            problems.append(f"the checks run {program} from inside the work copy, where the "
                            "agents could change it")
    return problems


def _search(tools: str) -> str:
    """Where to look for programs: the tools folder, then the usual places."""
    return os.pathsep.join(filter(None, [tools, os.environ.get("PATH", "")]))


def _find(program: str, tools: str) -> str:
    """The program's full path, or nothing. Links are not followed: in a virtual
    environment they lead to the Python it was made from, which has no test tools."""
    found = shutil.which(program, path=_search(tools))
    return os.path.abspath(found) if found else ""


def run_checks(
    commands: Sequence[Sequence[str]], tools: str, work: Path, minutes: float,
) -> str:
    """Run each check. Return what went wrong, or "" if all passed.

    `tools` is a folder to look for their programs in first, if there is one.
    `minutes` is for all of them together.
    """
    end = time.monotonic() + minutes * 60
    # A test may leave something running that still holds a file open. That
    # must not turn a finished check into a crash.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        for command in commands:
            program = _find(command[0], tools)
            problem = (_run([program, *command[1:]], work, _environment(home, tools), end)
                       if program else "there is no such program")
            if problem:
                return f"{' '.join(command)}: {problem}"
    return ""


def _run(command: Sequence[str], work: Path, env: dict[str, str], end: float) -> str:
    # The output goes to a file. With a pipe, a program the tests left running
    # could keep us waiting after the tests had ended.
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(
                command, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as error:
            return f"could not be started: {error}"
        try:
            code = process.wait(timeout=max(0.0, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            return "ran out of time"
        finally:
            if process.poll() is None:
                _stop_all(process)
        if code == 0:
            return ""
        output.seek(0)
        lines = output.read().decode("utf-8", "replace").splitlines()[-_LINES_KEPT:]
        return "\n".join([f"failed with exit code {code}", *lines])


def _environment(home: str, tools: str) -> dict[str, str]:
    env = {name: os.environ[name] for name in _PASSED_ON if name in os.environ}
    env["PATH"] = _search(tools)
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
        env[name] = home
    # Keep these tools from leaving files in the work copy.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_ADDOPTS"] = "-p no:cacheprovider"
    env["MYPY_CACHE_DIR"] = os.path.join(home, "mypy")
    return env


def _stop_all(process: subprocess.Popen[bytes]) -> None:
    """Stop the check and everything it started."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                       stdin=subprocess.DEVNULL, capture_output=True, check=False)
    else:
        os.killpg(process.pid, signal.SIGKILL)
    process.kill()
    process.wait()
