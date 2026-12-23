"""Drives one run at a time by running the `astromech` command.

The panel has no second way of running a runbook. Each button runs the command
a person would type, so every check the command makes still holds. The run is a
program of its own that writes to a log file: closing the panel does not stop it.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ..scomp.reader import LogLine, News, read_news

_BUSY, _CHANGED, _PAUSED, _BAD_REQUEST = 4, 5, 6, 64
_COMMAND_SECONDS = 120  # plan and approve; a run has no limit
RUN = "Run"  # who a line is from when the line itself doesn't say
EVIDENCE = "Approved in the Astromech panel"

StatusReader = Callable[[str], "dict[str, Any] | None"]


class Refused(Exception):
    """The button did nothing. The message is for the person who pressed it."""


@dataclass(frozen=True)
class Field:
    """One input box."""

    name: str
    description: str = ""
    required: bool = False
    default: str | None = None
    value: str = ""  # what the box starts with


@dataclass(frozen=True)
class Commands:
    """How to run `astromech` on this runbook and store."""

    program: Sequence[str]
    flags: Sequence[str]
    environ: Mapping[str, str]
    shown: Callable[..., str]  # (command, run id, *flags) -> what a person would type

    def line(self, command: str, *extra: str) -> list[str]:
        return [*self.program, command, *self.flags, *extra]


class Driver:
    """The one run the panel shows, if any."""

    def __init__(
        self, *, runbook_id: str, version: str, stages: Sequence[Mapping[str, Any]],
        fields: Sequence[Field], lists_inputs: bool, resource: str, user: str,
        folder: Path, commands: Commands, read_status: StatusReader,
        run_id: str | None = None, log_folder: Path | None = None,
    ) -> None:
        self._runbook_id = runbook_id
        self._version = version
        self._stages = [dict(stage) for stage in stages]
        self._fields = tuple(fields)
        self._lists_inputs = lists_inputs
        self._resource = resource
        self._user = user
        self._folder = folder
        self._commands = commands
        self._read_status = read_status
        self._log_folder = log_folder  # where the runbook writes logs of its own

        self._pressing = threading.Lock()  # one button at a time
        self._lock = threading.Lock()  # guards the fields below
        self._run_id = run_id
        self._log = self._log_for(run_id) if run_id else None
        self._process: subprocess.Popen[bytes] | None = None
        self._problem: str | None = None  # why the last run never started

    # -- the buttons ---------------------------------------------------- #

    def start(self, inputs: Mapping[str, str], resource: str) -> None:
        """Start a new run. Boxes left empty are left off, so defaults apply."""
        with self._one_press():
            if self._run_id is not None:
                raise Refused("There is already a run here. Choose New run first.")
            unknown = set(inputs) - {field.name for field in self._fields}
            if unknown:
                raise Refused(f"There is no input called {', '.join(sorted(unknown))}.")
            if not resource.strip():
                raise Refused("Say what this run acts on.")
            self._check_same_code()
            given = {name: value for name, value in inputs.items() if value != ""}
            run_id = f"panel-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
            self._launch(run_id, resource.strip(), given)

    def carry_on(self, run_id: str) -> None:
        """Run the same run again, with the inputs it began with."""
        with self._one_press():
            now = self._expect(run_id, "carry-on")
            self._relaunch(now)

    def approve(self, run_id: str, stage: str) -> None:
        """Approve the stage the run is waiting at, then carry on."""
        with self._one_press():
            now = self._expect(run_id, "approve")
            if now["stage"] != stage:
                raise Refused(f"The run is not waiting at {stage} any more.")
            done = self._command(
                "approve", f"--run-id={run_id}", f"--stage={stage}",
                f"--by={self._user}", f"--evidence={EVIDENCE}")
            log = self._log_for(run_id)
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("ab") as file:
                file.write(done.stdout)
            if done.returncode != 0:
                raise Refused(_last_line(done.stdout) or "The approval was not recorded.")
            self._relaunch(now)

    def new(self, run_id: str) -> None:
        """Put this run away, so another can be started. The run itself stays."""
        with self._one_press():
            self._expect(run_id, "new")
            with self._lock:
                self._run_id = self._log = self._process = self._problem = None

    # -- what the page shows -------------------------------------------- #

    def about(self) -> dict[str, Any]:
        """What never changes while the panel is open."""
        return {
            "runbook": self._runbook_id,
            "fields": [asdict(field) for field in self._fields],
            "lists_inputs": self._lists_inputs,
            "resource": self._resource,
            "user": self._user,
        }

    def now(self) -> dict[str, Any]:
        """Where the run is, and which buttons make sense."""
        with self._lock:
            run_id, process, problem = self._run_id, self._process, self._problem
        nothing: dict[str, Any] = {
            "run_id": None, "state": "ready", "message": problem, "stage": None,
            "stages": self._stages, "resource": None, "inputs": None,
            "buttons": ["start"], "command": None,
        }
        if run_id is None:
            return nothing

        # In this order: if the program has ended, the status is the final one.
        code = process.poll() if process is not None else None
        going = process is not None and code is None
        status = self._read_status(run_id)
        result = self._result(run_id) if code is not None else {}
        if status is None:
            if going:  # it takes a moment to write its first record
                return {**nothing, "run_id": run_id, "state": "running", "buttons": [],
                        "message": None}
            # It never became a run: the boxes are wrong, or something else is
            # working on the same thing. Give the boxes back.
            why = result.get("message") or f"It stopped before it began (exit code {code})."
            with self._lock:
                if self._run_id == run_id and self._process is process:
                    self._run_id = self._process = None
                    self._problem = str(why)
            return {**nothing, "message": str(why)}

        now = {
            "run_id": run_id, "stage": status["stage"], "stages": status["stages"],
            "resource": status["resource_id"], "inputs": status["run"]["inputs"],
            "message": status["message"], "buttons": [], "command": None,
        }
        if going or status["outcome"] == "busy":
            return {**now, "state": "running", "message": None}
        if status["outcome"] == "succeeded":
            return {**now, "state": "succeeded", "message": None, "buttons": ["new"]}
        if code == _CHANGED or status["runbook_version"]["state"] == "changed":
            return {**now, "state": "changed", "buttons": ["new"],
                    "message": result.get("message") or "The runbook changed since this run began.",
                    "command": self._commands.shown("repin", run_id)}
        # The run did nothing this time, so its status can't say why.
        if code in (_BUSY, _PAUSED, _BAD_REQUEST):
            state = "paused" if code == _PAUSED else "stopped"
            return {**now, "state": state, "message": result.get("message"),
                    "buttons": ["carry-on", "new"]}
        if status["outcome"] == "waiting-for-approval":
            waiting = next(s for s in status["stages"] if s["id"] == status["stage"])
            if waiting["approved_by"]:
                return {**now, "state": "stopped", "buttons": ["carry-on", "new"],
                        "message": f"{waiting['approved_by']} approved {waiting['id']}, "
                                   "but the run hasn't carried on yet."}
            return {**now, "state": "waiting", "message": None, "buttons": ["approve", "new"]}
        if status["outcome"] == "failed":
            return {**now, "state": "failed", "buttons": ["carry-on", "new"]}
        # Nobody knows how a step ended. A person has to look, so no button
        # carries on; the page shows the command to use once they have.
        stage = next((s for s in status["stages"] if s["id"] == status["stage"]), None)
        if stage is not None and stage["reversibility"] in ("reversible", "read-only"):
            again = [f"--resource={now['resource']}",
                     *(f"--input={k}={v}" for k, v in now["inputs"].items())]
            command = self._commands.shown("run", run_id, *again)
        else:
            command = self._commands.shown("status", run_id)
        return {**now, "state": "unknown", "buttons": ["new"], "command": command}

    def lines(self, log_name: str, after: tuple[int, int] = (0, 0)) -> dict[str, Any]:
        """New lines in the log called `log_name`, and who each one is from.

        It is two files read as one: what the command printed, and the log the
        runbook wrote itself, if there is one. `after` is how much of each the
        page already has."""
        with self._lock:
            log, run_id = self._log, self._run_id
        if log is None or run_id is None:
            return {"log": "", "lines": [], "after": (0, 0), "restarted": log_name != ""}
        same = log_name == log.name
        printed, own = self._read_both(log, run_id, after if same else (0, 0))
        restarted = printed.restarted or own.restarted
        if restarted:  # one file began again, so show both from the start
            printed, own = self._read_both(log, run_id, (0, 0))
        return {
            "log": log.name, "after": (printed.position, own.position),
            "restarted": restarted or not same,
            "lines": [asdict(line) for line in [*map(_from_the_run, printed.lines), *own.lines]],
        }

    def _read_both(self, log: Path, run_id: str, after: tuple[int, int]) -> tuple[News, News]:
        own = News([], 0, restarted=False)
        name = f"{run_id}.log"
        if self._log_folder is not None and Path(name).name == name:  # a name, not a path
            own = read_news(self._log_folder / name, after[1])
        return read_news(log, after[0]), own

    # -- running the command -------------------------------------------- #

    @contextmanager
    def _one_press(self) -> Iterator[None]:
        if not self._pressing.acquire(blocking=False):
            raise Refused("Still working on the last button.")
        try:
            yield
        finally:
            self._pressing.release()

    def _expect(self, run_id: str, button: str) -> dict[str, Any]:
        """Where the run is now, if `button` still makes sense for it. The page
        may be out of date, or open twice."""
        now = self.now()
        if now["run_id"] != run_id or button not in now["buttons"]:
            raise Refused("The run has moved on. Look again.")
        return now

    def _check_same_code(self) -> None:
        """The page shows the stages as they were when the panel opened."""
        done = self._command("plan", "--json")
        try:
            current = json.loads(done.stdout)["runbook_version"]["current"]
        except (ValueError, KeyError, TypeError):
            raise Refused("The runbook can't be loaded any more: "
                          f"{_last_line(done.stdout) or 'no reason given'}") from None
        if current != self._version:
            raise Refused("The runbook's code changed since the panel opened. "
                          "Close the panel and open it again.")

    def _command(self, command: str, *extra: str) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                self._commands.line(command, *extra), env=dict(self._commands.environ),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=_COMMAND_SECONDS, **_out_of_sight())
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise Refused(f"astromech {command} could not be run: {error}") from error

    def _relaunch(self, now: Mapping[str, Any]) -> None:
        self._launch(now["run_id"], now["resource"], now["inputs"])

    def _launch(self, run_id: str, resource: str, inputs: Mapping[str, str]) -> None:
        log = self._log_for(run_id)
        result = _result_file(log)
        line = self._commands.line(
            "run", f"--run-id={run_id}", f"--resource={resource}",
            f"--started-by={self._user}", f"--result-file={result}",
            *(f"--input={name}={value}" for name, value in inputs.items()))
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            result.unlink(missing_ok=True)  # the last attempt's
            with log.open("ab") as file:
                process = subprocess.Popen(
                    line, env=dict(self._commands.environ), stdin=subprocess.DEVNULL,
                    stdout=file, stderr=subprocess.STDOUT, **_out_of_sight())
        except (OSError, ValueError) as error:
            raise Refused(f"The run could not be started: {error}") from error
        with self._lock:
            self._run_id, self._log, self._process = run_id, log, process
            self._problem = None

    def _result(self, run_id: str) -> dict[str, Any]:
        try:
            result = json.loads(_result_file(self._log_for(run_id)).read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return result if isinstance(result, dict) else {}

    def _log_for(self, run_id: str) -> Path:
        """This run's log. Ids can hold anything, so the hash keeps names apart."""
        both = f"{self._runbook_id}|{run_id}"
        readable = re.sub(r"[^A-Za-z0-9.-]+", "_", f"{self._runbook_id}-{run_id}")[:80]
        return self._folder / f"{readable}-{hashlib.sha256(both.encode()).hexdigest()[:8]}.log"


def _from_the_run(line: LogLine) -> LogLine:
    """Name what Astromech prints. A runbook can also print lines that say who."""
    if line.date:
        return line
    level = 3 if line.text.startswith("ERROR: ") else 2 if line.text.startswith("WARNING: ") else 1
    return replace(line, who=RUN, level=level)


def _result_file(log: Path) -> Path:
    return log.with_suffix(".json")


def _last_line(output: bytes) -> str:
    lines = output.decode("utf-8", errors="replace").strip().splitlines()
    return lines[-1].removeprefix("ERROR: ") if lines else ""


def _out_of_sight() -> dict[str, Any]:
    """No window, and Ctrl+C in the panel's terminal doesn't reach the run."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW
                | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}
