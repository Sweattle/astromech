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

from ..audit import StoredAuditRecord
from ..models import Choice, Connection, Model
from ..runner import NOTHING_TO_DO, SENT_BACK
from ..runs import describe_failed
from ..scomp.reader import LogLine, News, read_news
from ..sets import left_by_run, web_address
from .limits import DROIDS
from .lights import lights
from .printed import in_order
from .times import read_times

_BUSY, _CHANGED, _PAUSED, _BAD_REQUEST = 4, 5, 6, 64
_COMMAND_SECONDS = 120  # plan and approve; a run has no limit
_NO_RUN = Path("no-run-yet")
RUN = "Run"  # who a line is from when the line itself doesn't say
EVIDENCE = "Approved in the Astromech panel"

StatusReader = Callable[[str], "dict[str, Any] | None"]
TrailReader = Callable[[str], Sequence[StoredAuditRecord]]


class Refused(Exception):
    """The button did nothing. The message is for the person who pressed it."""


# What `run` prints that the stage tiles already show. It's left out when the
# runbook writes a log of its own; other runbooks have little else to show.
_ON_THE_TILES = re.compile(
    r"Stage \d+ of \d+: \S+ (started|done( in .+)?|already done on an earlier run, skipped"
    r"|is waiting for approval)$|Stage \S+ of run \S+ approved by "
    r"|WARNING: Run \S+ is waiting for approval"
    r"|Run \S+ of \S+: \S+$|  \d+\. \S+ \(.+$|Run \S+ is done\.$")


@dataclass(frozen=True)
class Field:
    """One parameter box."""

    name: str
    description: str = ""
    required: bool = False
    default: str | None = None
    value: str = ""  # what the box starts with
    choices: tuple[Choice, ...] = ()
    remember: bool = False  # start with what the newest run had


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
        fields: Sequence[Field], lists_parameters: bool, resource: str, user: str,
        folder: Path, commands: Commands, read_status: StatusReader,
        run_id: str | None = None, log_folder: Path | None = None,
        read_trail: TrailReader = lambda run_id: [],
        recent_runs: Callable[[int], Sequence[str]] = lambda most: [],
    ) -> None:
        self._runbook_id = runbook_id
        self._version = version
        self._stages = [dict(stage) for stage in stages]
        self._fields = tuple(fields)
        self._lists_parameters = lists_parameters
        self._resource = resource
        self._user = user
        self._folder = folder
        self._commands = commands
        self._read_status = read_status
        self._log_folder = log_folder  # where the runbook writes logs of its own
        self._read_trail = read_trail
        self._recent_runs = recent_runs  # newest first

        self._pressing = threading.Lock()  # one button at a time
        self._lock = threading.Lock()  # guards the fields below
        self._run_id = run_id
        self.away: str | None = None  # the newest run when a new job began: not ours now
        self._log = self._log_for(run_id) if run_id else None
        self._process: subprocess.Popen[bytes] | None = None
        self._problem: str | None = None  # why the last run never started

    # -- the buttons ---------------------------------------------------- #

    def start(
        self, parameters: Mapping[str, str], resource: str,
        job: tuple[str, str] | None = None,
    ) -> None:
        """Start a new run. Boxes left empty are left off, so defaults apply. `job` is
        a trip's id and this runbook's name in the set: the run is named for them, as
        `run --set` would name it, unless the trip has had that run already."""
        with self._one_press():
            if self._run_id is not None:
                raise Refused("There is already a run here. Choose New run first.")
            unknown = set(parameters) - {field.name for field in self._fields}
            if unknown:
                raise Refused(f"There is no parameter called {', '.join(sorted(unknown))}.")
            if not resource.strip():
                raise Refused("Say what this run acts on.")
            self._check_same_code()
            given = {name: value for name, value in parameters.items() if value != ""}
            run_id, trip = new_id(), None
            if job is not None:
                named = "-".join(job)
                if Path(named).name == named and self._read_status(named) is None:
                    run_id, trip = named, job[0]
            self._launch(run_id, resource.strip(), given, trip)

    def carry_on(self, run_id: str) -> None:
        """Run the same run again, with the parameters it began with."""
        with self._one_press():
            now = self._expect(run_id, "carry-on")
            self._relaunch(now)

    def pause(self, run_id: str) -> None:
        """Stop before the next stage. The stage that is going finishes."""
        self._ask_pause(run_id, "pause")

    def keep_going(self, run_id: str) -> None:
        """Take a pause back, if the run hasn't stopped yet."""
        self._ask_pause(run_id, "keep-going", "--cancel")

    def _ask_pause(self, run_id: str, button: str, *extra: str) -> None:
        with self._one_press():
            self._expect(run_id, button)
            done = self._command("pause", f"--run-id={run_id}", f"--by={self._user}", *extra)
            if done.returncode != 0:
                raise Refused(_last_line(done.stdout) or "The run could not be asked to pause.")

    def approve(self, run_id: str, stage: str, read: str | None = None) -> None:
        """Approve the stage the run is waiting at, then carry on. `read` is the
        text the person was shown, if there was any."""
        with self._one_press():
            now = self._expect(run_id, "approve")
            if now["stage"] != stage:
                raise Refused(f"The run is not waiting at {stage} any more.")
            if now["for_approval"] != read:
                raise Refused("What you would be approving has changed. Read it again.")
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

    def put_away(self) -> str | None:
        """For a new job: show no run, and count none from before. The run itself stays.
        Gives the run that is not to be counted."""
        with self._one_press():
            newest = next(iter(self._recent_runs(1)), None)
            with self._lock:
                self.away = newest
                self._run_id = self._log = self._process = self._problem = None
        return newest

    def _latest(self) -> str | None:
        newest = next(iter(self._recent_runs(1)), None)
        return None if newest == self.away else newest

    # -- what the page shows -------------------------------------------- #

    def about(self) -> dict[str, Any]:
        """What only changes when a run is started."""
        return {
            "runbook": self._runbook_id,
            "fields": [_field_for_page(self._as_last_time(field)) for field in self._fields],
            "lists_parameters": self._lists_parameters,
            "resource": self._resource,
            "user": self._user,
        }

    def droids(self) -> dict[str, Any] | None:
        """The choice of AI, if every one is an AI the panel has a droid for."""
        field = self._droid_field()
        if field is None:
            return None
        run = self._now()["parameters"]
        if run is None:  # what the last job had, if it can be picked again
            last = self._last_parameters(field)
            run = last if last.get(field.name) in [choice.value for choice in field.choices] else {}
        return {"choices": [_with_usual(shown, choice.connection) for shown, choice in zip(
                    _field_for_page(field)["choices"], field.choices, strict=True)],
                "value": run.get(field.name, field.value), "crew": run.get("crew", "")}

    def checks(self) -> dict[str, Callable[[], str]] | None:
        """How to find out if each droid can be used, for those that say. None if it has
        no droids."""
        field = self._droid_field()
        if field is None:
            return None
        return {choice.value: choice.check for choice in field.choices if choice.check}

    def models(self) -> dict[str, Callable[[], Sequence[Model]]] | None:
        """How to find out which models each droid could use, for those that say."""
        field = self._droid_field()
        if field is None:
            return None
        return {choice.value: choice.models for choice in field.choices if choice.models}

    def connections(self) -> dict[str, Connection] | None:
        """How each droid that has to be told where it is reached is connected."""
        field = self._droid_field()
        if field is None:
            return None
        return {choice.value: choice.connection for choice in field.choices if choice.connection}

    def _droid_field(self) -> Field | None:
        field = next((field for field in self._fields if field.name == "models"), None)
        if field is None or not field.choices or not {
                choice.value for choice in field.choices} <= DROIDS:
            return None
        return field

    def _last_parameters(self, field: Field) -> dict[str, str]:
        """What the newest run was given, if this field is to start as it was then."""
        newest = self.newest_run() if field.remember else None
        return newest["run"]["parameters"] if newest else {}

    def _as_last_time(self, field: Field) -> Field:
        value = self._last_parameters(field).get(field.name)
        known = value in [choice.value for choice in field.choices]
        return replace(field, value=value) if value is not None and known else field

    def now(self) -> dict[str, Any]:
        """Where the run is, which buttons make sense, and how long it has taken."""
        now = self._now()
        run_id, going = now["run_id"], now["state"] == "running"
        begun = now["parameters"] is not None  # until then it has no records
        trail = self._read_trail(run_id) if begun else []
        times = read_times(trail, going=going)
        # A moment, not a count that changes on every look.
        since = times.since.timestamp() * 1000 if times.since else None
        done = [(one.record.stage.value, one.record.after_state or "") for one in trail
                if one.record.stage and one.record.action == "stage-completed"]
        idle, sent_back = ({stage for stage, after in done if after.endswith(ending)}
                           for ending in (NOTHING_TO_DO, SENT_BACK))
        left, by_last = web_address(trail, self._stages[-1]["id"]) if trail else (None, False)
        your_turn = now["state"] == "succeeded" and by_last
        return {**now, "left": left, "your_turn": your_turn, "worked": times.worked, "since": since,
                "stages": lights([
                    {**stage, "idle": stage["id"] in idle, "sent_back": stage["id"] in sent_back}
                    for stage in now["stages"]],
                    asking=None if now["state"] == "running" else now["stage"])}

    def newest_run(self) -> Mapping[str, Any] | None:
        """The status of this runbook's newest run, from before the panel opened too."""
        run_id = self._latest()
        return self._read_status(run_id) if run_id is not None else None

    def pick_up(self, run_id: str) -> None:
        """Show a run from before the panel opened."""
        with self._lock:
            self._run_id, self._log = run_id, self._log_for(run_id)

    def last_finished(self, *, earlier: bool) -> str | None:
        """This runbook's newest run, if it finished. `earlier` also counts runs
        from before the panel opened. An older one is never used in its place."""
        run_id = self._run_id
        if run_id is None and earlier:
            run_id = self._latest()
        status = self._read_status(run_id) if run_id is not None else None
        succeeded = status is not None and status["outcome"] == "succeeded"
        return left_by_run("run", run_id, succeeded, lambda: [])

    def last_fingerprint(self, *, earlier: bool) -> str | None:
        """The last fingerprint a stage of that run recorded."""
        run_id = self.last_finished(earlier=earlier)
        return left_by_run("fingerprint", run_id, True,
                           lambda: self._read_trail(run_id) if run_id else [])

    def usage(self) -> dict[str, Any] | None:
        """What the run's agents have used, or the newest run's while there is none here.
        A runbook that has agents says so in a file beside its log."""
        run_id = self._run_id
        last = run_id is None
        if run_id is None:
            run_id = self._latest()
        name = f"{run_id}.usage.json"
        if self._log_folder is None or run_id is None or Path(name).name != name:
            return None
        try:
            file = self._log_folder / name
            said, written = json.loads(file.read_text(encoding="utf-8")), file.stat().st_mtime
            agents = [{"name": str(agent), "tokens": int(tokens)}
                      for agent, tokens in said["agents"].items()]
            read, cached, limit = int(said["read"]), int(said["cached"]), said["limit"]
            return {"agents": agents, "last": last, "written": written,
                    "cached": round(100 * cached / read) if read else 0,
                    "limit": None if limit is None else int(limit)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _now(self) -> dict[str, Any]:
        with self._lock:
            run_id, process, problem = self._run_id, self._process, self._problem
        nothing: dict[str, Any] = {
            "run_id": None, "state": "ready", "message": problem, "stage": None,
            "stages": self._stages, "resource": None, "parameters": None,
            "buttons": ["start"], "command": None, "for_approval": None,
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
            "resource": status["resource_id"], "parameters": status["run"]["parameters"],
            # The start is the ledger's own word for a failure that is certain.
            "message": (status["message"] or "").removeprefix("lro-failed: ") or None,
            "buttons": [], "command": None,
            "for_approval": None,
        }
        if going or status["outcome"] == "busy":
            return {**now, "state": "running", "message": None,
                    "buttons": self._while_going(status)}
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
            shown = status["for_approval"]
            return {**now, "state": "waiting", "message": shown["problem"],
                    "for_approval": shown["text"],
                    "buttons": ["new"] if shown["problem"] else ["approve", "new"]}
        stage = next((s for s in status["stages"] if s["id"] == status["stage"]), None)
        if status["outcome"] == "failed":
            if stage is None or stage["state"] != "failed":
                return {**now, "state": "failed", "buttons": ["carry-on", "new"]}
            # The failure is saved, so running again would only stop here again.
            return {**now, "state": "failed", "buttons": ["new"],
                    "message": _and_then(now["message"], describe_failed(stage)
                                         + " Once it's reopened, choose Carry on. "
                                           "Reopen it with:"),
                    "command": self._commands.shown("reopen", run_id, f"--stage={stage['id']}")}
        if status["outcome"] == "paused":
            return {**now, "state": "paused", "buttons": ["carry-on", "new"]}
        # Nobody knows how a step ended. One that can be undone is safe to do
        # again. For any other a person has to look first, so no button carries
        # on; the page shows the command to use once they have.
        # Nothing of this stage has been started: it was reopened, say.
        if stage is not None and stage["state"] in ("intended", "not-started"):
            return {**now, "state": "unknown", "buttons": ["carry-on", "new"]}
        if stage is not None and stage["reversibility"] in ("reversible", "read-only"):
            return {**now, "state": "unknown", "buttons": ["carry-on", "new"],
                    "message": _and_then(now["message"], f'"{stage["id"]}" can be undone, '
                                                         "so Carry on does it again.")}
        return {**now, "state": "unknown", "buttons": ["new"],
                "command": self._commands.shown("status", run_id)}

    @staticmethod
    def _while_going(status: Mapping[str, Any]) -> list[str]:
        """A pause comes before the next stage, so the last one can't have one."""
        ids = [stage["id"] for stage in status["stages"]]
        if status["outcome"] != "busy" or status["stage"] not in ids[:-1]:
            return []
        return ["keep-going" if status["run"]["pause_asked_by"] else "pause"]

    def lines(self, log_name: str, after: tuple[int, int] = (0, 0)) -> dict[str, Any]:
        """New lines in the log called `log_name`, and who each one is from.

        It is two files read as one: what the command printed, and the log the
        runbook wrote itself, if there is one. `after` is how much of each the
        page already has. New lines come as they are found; from the start, the two
        are put in the order they happened."""
        with self._lock:
            log, run_id = self._log, self._run_id
        if log is None or run_id is None:
            return {"log": "", "lines": [], "after": (0, 0), "restarted": log_name != ""}
        same = log_name == log.name
        printed, own = self._read_both(log, run_id, after if same else (0, 0))
        restarted = printed.restarted or own.restarted
        if restarted:  # one file began again, so show both from the start
            printed, own = self._read_both(log, run_id, (0, 0))

        def show(line: LogLine) -> bool:
            return self._log_folder is None or not _ON_THE_TILES.match(line.text)

        said = [_from_the_run(line) for line in printed.lines]
        if own.lines and (restarted or not same or after == (0, 0)):
            lines = in_order(said, own.lines, self._read_trail(run_id), show)
        else:
            lines = [*filter(show, said), *own.lines]
        return {
            "log": log.name, "after": (printed.position, own.position),
            "restarted": restarted or not same,
            "lines": [asdict(line) for line in lines],
        }

    def trace(self, after: tuple[int, int]) -> dict[str, Any]:
        """The same lines, for the Scomp Trace window. It is told the log's whole path."""
        with self._lock:
            name = self._log.name if self._log else ""
        return {**self.lines(name, after), "log": str(self.trace_log() or _NO_RUN)}

    def trace_log(self) -> Path | None:
        """The log Scomp Trace names: the runbook's own, which has each CLI's stream
        beside it, or else what the command printed."""
        with self._lock:
            log, run_id = self._log, self._run_id
        name = f"{run_id}.log"
        if (run_id is not None and self._log_folder is not None and Path(name).name == name
                and (self._log_folder / name).is_file()):
            return self._log_folder / name
        return log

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
        self._launch(now["run_id"], now["resource"], now["parameters"])

    def _launch(
        self, run_id: str, resource: str, parameters: Mapping[str, str], trip: str | None = None,
    ) -> None:
        log = self._log_for(run_id)
        result = _result_file(log)
        line = self._commands.line(
            "run", f"--run-id={run_id}", f"--resource={resource}",
            f"--started-by={self._user}", f"--result-file={result}",
            *([f"--trip={trip}"] if trip else []),
            *(f"--parameter={name}={value}" for name, value in parameters.items()))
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


def _field_for_page(field: Field) -> dict[str, Any]:
    """The field as the page gets it. A choice's check, models and connection are code, so they
    stay here."""
    shown = asdict(replace(field, choices=tuple(
        replace(choice, check=None, models=None, connection=None) for choice in field.choices)))
    for choice in shown["choices"]:
        del choice["check"], choice["models"], choice["connection"]
    return shown


def _with_usual(shown: dict[str, Any], connection: Connection | None) -> dict[str, Any]:
    """A droid for the page: whether it has a connection, and the model chosen there for the
    roles that name none."""
    if connection is not None:
        usual = connection.usual()
        for role in shown["crew"]:
            role["model"] = role["model"] or usual
    return {**shown, "connects": connection is not None}


def _from_the_run(line: LogLine) -> LogLine:
    """Name what Astromech prints. A runbook can also print lines that say who."""
    if line.date:
        return line
    # Python's own log has a name after the word, and Astromech has a colon.
    level = 3 if re.match("ERROR[: ]", line.text) else 2 if re.match("WARNING[: ]", line.text) else 1
    return replace(line, who=RUN, level=level)


def _and_then(message: str | None, more: str) -> str:
    return f"{message.rstrip('. ')}. {more}" if message else more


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


def new_id() -> str:
    """For a run, or for a job's trip through a set."""
    return f"panel-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
