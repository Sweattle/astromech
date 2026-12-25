"""Runs the contract's checks: the project's own tests and type checker.

Take care here. Running the tests runs code the Coder just wrote, as you, on
your computer. Limiting the Coder's tools does nothing about that. So the tests
get a nearly empty environment, with no sign-in tokens and a throwaway home
folder. That lowers the risk. It is not a wall: only a separate Windows account
or a container would be.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

# All that is passed on. Anything not named here, such as a token, is left out.
_PASSED_ON = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "LANG", "LC_ALL", "USERNAME", "USER",
)
_LINES_KEPT = 60


def run_checks(
    commands: Sequence[Sequence[str]], python: Path, work: Path, minutes: float,
) -> str:
    """Run each check with `python`. Return what went wrong, or "" if all passed.

    `minutes` is for all of them together.
    """
    end = time.monotonic() + minutes * 60
    # A test may leave something running that still holds a file open. That
    # must not turn a finished check into a crash.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        for command in commands:
            problem = _run([str(python), *command], work, _environment(home), end)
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


def _environment(home: str) -> dict[str, str]:
    env = {name: os.environ[name] for name in _PASSED_ON if name in os.environ}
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
