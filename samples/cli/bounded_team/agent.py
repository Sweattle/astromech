"""Asks one AI agent for one answer, in a fixed format.

Every call is a fresh process that remembers nothing from any other. Here are Claude Code
and what every AI needs. codex.py, grok.py and gemini.py have the others, and vendors.py
picks between them.
What the agent does goes into the live log as it happens.

Two things can go wrong, and they are kept apart:

* BadAnswer: the agent finished, but its answer can't be used. Worth asking again.
* AgentStopped: it could not finish (signed out, usage limit, out of time).
  Asking again would only fail again, so the run stops.
"""

from __future__ import annotations

import functools
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import Future, wait
from contextlib import suppress
from dataclasses import dataclass
from io import TextIOWrapper
from pathlib import Path
from typing import Any, ParamSpec, Protocol

from astromech.processtree import ProcessTree, StopSignals, ask_program

from . import usage as tokens_used
from .clilog import keeping
from .agentlog import AgentLog
from .runlog import RunLog, Speaker

P = ParamSpec("P")

# Claude Code signs some of its own notices with this instead of a model name.
_NOT_A_MODEL = "<synthetic>"

# The token counts in Claude Code's final result: what the log calls each, and its name there.
_COUNTS = (
    ("normal input", "input_tokens"),
    ("cache writes", "cache_creation_input_tokens"),
    ("cache reads", "cache_read_input_tokens"),
    ("output", "output_tokens"),
)


_ANSWER_SECONDS = 60  # for a tool to answer about itself
_LOOK_SECONDS = 0.2  # how often a wait stops to see whether it should go on
_LAST_WORDS_SECONDS = 2  # for output that is still on its way when an agent has ended


class Working(Protocol):
    """An agent at work: a program here, or a session on a server."""

    def kill(self) -> None: ...


_working: set[Working] = set()  # the agents, on any thread

# The AIs that can do the work, as a runbook's `models` parameter and the contract say it.
CLAUDE_CODE = "ClaudeCode"
CODEX = "Codex"
GROK = "Grok"
GEMINI = "Gemini"
COPILOT = "Copilot"


class BadAnswer(Exception):
    """The agent's answer is missing or can't be used."""


class AgentStopped(Exception):
    """The agent could not finish."""


class NoAnswer(Exception):
    """The AI's tool didn't say whether it is signed in. That isn't a no: it may be offline."""

    def __init__(self, name: str, command: str) -> None:
        super().__init__(f"could not check whether {name} is signed in: check the network, "
                         f"then run `{command}` to see what it says")


class NotStarted(Exception):
    """The AI's tool could not be started. That has nothing to do with the network."""

    def __init__(self, program: str, reason: str) -> None:
        super().__init__(f"could not start {program}: {reason}. Install it again, or pick "
                         "another AI")


@dataclass(frozen=True)
class Role:
    """One kind of agent: who it is, and the limits it works under."""

    speaker: Speaker
    model: str  # an exact version, never a nickname such as "opus"
    effort: str
    tools: tuple[str, ...]  # the only tools it is given
    minutes: float  # how long one call may take
    dollars: float  # the most one call may spend, at list price. 0 if the AI only counts tokens
    models: str = CLAUDE_CODE
    progress: bool = True


@dataclass(frozen=True)
class Call:
    """One question for one agent. See `vendors.ask`."""

    role: Role
    prompt: str
    answer_format: Mapping[str, Any]
    folder: Path
    log: RunLog
    attempt: int | None
    spent: Callable[[float], None]
    used: Callable[[int], None]
    claude: Sequence[str]


def ask_claude(call: Call) -> dict[str, Any]:
    """Ask Claude Code. It says what it cost, so `spent` is told and not `used`."""
    role, folder, log = call.role, call.folder, call.log
    command = [
        *(_found(call.claude) or call.claude), "-p",
        "--model", role.model, "--effort", role.effort,
        "--tools", ",".join(role.tools),
        "--max-budget-usd", str(role.dollars),
        "--json-schema", json.dumps(call.answer_format),
        "--output-format", "stream-json", "--verbose",
        # Leave out this person's own settings, plugins and saved sessions, so
        # every run gets the same agent.
        "--safe-mode", "--restricted", "--no-session-persistence",
    ]
    if "Edit" in role.tools:
        # Nobody is there to say yes to each edit. This says yes to edits in
        # `folder` only: anywhere else, and Git's own files, are still refused.
        command += ["--permission-mode", "acceptEdits"]
    results: list[dict[str, Any]] = []
    try:
        model_named = _run(command, call.prompt, role, folder, log, results)
    finally:
        log_tokens(call, "Claude Code", results[-1] if results else None)
        cost = results[-1].get("total_cost_usd") if results else None
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0:
            call.spent(cost)
    result = results[-1]

    if result.get("is_error"):
        # Claude Code gives up by itself after several badly shaped answers.
        if "structured_output" in str(result.get("subtype")):
            raise BadAnswer("the answer was not in the format asked for")
        reason = result.get("result") or result.get("errors") or result.get("subtype")
        raise AgentStopped(f"the {role.speaker.value} stopped: {reason}")
    if not model_named:
        raise AgentStopped(f"nothing shows which model answered for the {role.speaker.value}")
    answer = result.get("structured_output")
    if not isinstance(answer, dict):
        raise BadAnswer("there was no answer in the format asked for")

    seconds = float(result.get("duration_ms") or 0) / 1000
    dollars = float(result.get("total_cost_usd") or 0)
    log.write(Speaker.ASTROMECH, f"The {role.speaker.value} finished in {seconds:.0f}s "
                                 f"(about ${dollars:.2f} at list price)")
    return answer


# What counts as new: everything but what came from the cache.
NEW_TOKENS = ("input_tokens", "cache_creation_input_tokens", "output_tokens")


def count(usage: Mapping[str, Any], names: Sequence[str]) -> int:
    counts = [usage.get(name) for name in names]
    return sum(one for one in counts if type(one) is int and one > 0)


def log_tokens(call: Call, ai: str, result: Mapping[str, Any] | None) -> None:
    """Write down the tokens a call used, for the log and the panel. In the log, a
    count we don't have is never a 0."""
    log, role = call.log, call.role
    usage = result.get("usage") if result else None
    if not isinstance(usage, dict):
        usage = {}
    cached = count(usage, ["cache_read_input_tokens"])
    if new := count(usage, NEW_TOKENS):
        tokens_used.add(log, role.speaker, new=new, cached=cached,
                        read=cached + count(usage, NEW_TOKENS[:2]))
    counts: list[str] = []
    missing = 0
    for label, key in _COUNTS:
        value = usage.get(key)
        # Not isinstance: true and false would pass for 1 and 0.
        if type(value) is int and value >= 0:
            counts.append(f"{label} {value}")
        else:
            counts.append(f"{label} not reported")
            missing += 1
    tokens = (f"{ai} reported no token counts" if missing == len(_COUNTS)
              else ", ".join(counts))
    which = "" if call.attempt is None else f", attempt {call.attempt}"
    log.write(Speaker.ASTROMECH,
              f"Tokens for the {role.speaker.value} ({role.model}){which}: {tokens}")


def _run(
    command: Sequence[str], prompt: str, role: Role, folder: Path, log: RunLog,
    results: list[dict[str, Any]],
) -> bool:
    """Run the command to its end.

    Each final result it reports is added to `results` as it arrives, so the caller
    has it even if this raises. Returns whether it named the model we asked for.
    """
    agent_log = AgentLog(log, role.speaker, folder)
    model_named = False

    def add(line: str) -> None:
        nonlocal model_named
        agent_log.add(line)
        event = read_event(line)
        model_named = check_model(event, role) or model_named
        if event.get("type") == "result":
            results.append(event)

    said = run_agent(command, prompt, role, folder,
                     keeping(log, role.speaker, "claude-code", add), clean_environment())
    if not results:
        raise AgentStopped(f"the {role.speaker.value} ended without reporting back: "
                           f"{said or 'it gave no reason'}")
    return model_named


def run_agent(
    command: Sequence[str], prompt: str, role: Role, folder: Path,
    add: Callable[[str], None], environment: Mapping[str, str],
) -> str:
    """Run the command to its end, giving `add` each line it prints as it arrives.
    Returns the last thing it said about what went wrong, usually nothing.

    However this ends, so does everything the agent started: a helper left working could
    change files after they were checked."""
    name = role.speaker.value
    if problem := unsafe_for_cmd(command):
        raise AgentStopped(f"could not start the {name}: {problem}")
    out_of_time = threading.Event()

    with tempfile.TemporaryFile() as errors, StopSignals() as signals:
        try:
            tree = ProcessTree(command, cwd=folder, env=environment,
                               stdin=subprocess.PIPE, stderr=errors)
        except (OSError, ValueError) as error:
            raise AgentStopped(f"could not start the {name}: {error}") from error

        def stop() -> None:
            out_of_time.set()
            tree.kill()

        timer = threading.Timer(role.minutes * 60, stop)
        try:
            _working.add(tree)
            timer.start()
            lines = _talk(tree, prompt, None if role.progress else "\n")
            while not out_of_time.is_set():
                signals.check()
                try:
                    line = lines.get(timeout=_LOOK_SECONDS)
                except queue.Empty:
                    continue
                if line is None or out_of_time.is_set():
                    break  # it has ended, or this is too late to count
                add(line)
        finally:
            timer.cancel()
            tree.kill()
            _working.discard(tree)

        if out_of_time.is_set():
            raise AgentStopped(f"the {name} ran past its {role.minutes:g} minutes")
        errors.seek(0)
        said = errors.read().decode("utf-8", "replace").strip().splitlines()
    return said[-1] if said else ""


def _talk(tree: ProcessTree, prompt: str, newline: str | None) -> queue.Queue[str | None]:
    """Give the agent its prompt, and collect the lines it prints. None comes after the last.

    Threads do the waiting, as nothing could cut it short: not the time limit, if something
    out of reach holds the output open, and not a signal."""
    process = tree.process
    assert process.stdin is not None and process.stdout is not None
    to_it, from_it = process.stdin, process.stdout
    lines: queue.Queue[str | None] = queue.Queue()

    def write() -> None:
        with (suppress(OSError),  # it has already ended; the caller works out why
              TextIOWrapper(to_it, "utf-8", "replace", newline=newline) as text):
            text.write(prompt)

    def read() -> None:
        with TextIOWrapper(from_it, "utf-8", "replace") as text:
            for line in text:
                lines.put(line)

    reader = threading.Thread(target=read, daemon=True)

    def finish() -> None:
        process.wait()
        # What it left running can hold the output open. Its last words get a moment.
        reader.join(_LAST_WORDS_SECONDS)
        tree.kill()
        reader.join(_LAST_WORDS_SECONDS)
        lines.put(None)

    reader.start()
    for work in (write, finish):
        threading.Thread(target=work, daemon=True).start()
    return lines


def wait_for(calls: Collection[Future[Any]], signals: StopSignals) -> None:
    """Wait for calls made on other threads. Only the main thread hears that it must stop, so
    it ends their agents too."""
    try:
        while wait(calls, timeout=_LOOK_SECONDS).not_done:
            signals.check()
    except BaseException:
        while wait(calls, timeout=_LOOK_SECONDS).not_done:
            for agent in list(_working):  # again and again: a call may just be starting one
                agent.kill()
        raise


def unsafe_for_cmd(command: Sequence[str]) -> str:
    """Why this command can't be given to a .cmd file, or nothing.

    Windows runs one with cmd.exe, which reads the line its own way first. It would take
    part of an argument for another command, or for the name of a setting."""
    if os.name != "nt" or Path(command[0]).suffix.lower() not in (".cmd", ".bat"):
        return ""
    line = subprocess.list2cmdline(command)
    outside = line.split('"')[::2]  # cmd.exe counts every quote, even \\"
    # One .cmd file that calls another doubles each ^, even between quotes.
    if (re.search(r"[%!^\r\n]", line) or line.count('"') % 2
            or re.search("[&|<>]", " ".join(outside))):
        return (f"{command[0]} is a .cmd file, which can't safely be given what it needs: "
                "install the .exe version, or use folders without & % ! or ^ in their names")
    return ""


def read_event(line: str) -> dict[str, Any]:
    """One line of the agent's output, or nothing if it can't be read."""
    try:
        event = json.loads(line)
    except ValueError:
        return {}
    return event if isinstance(event, dict) else {}


def check_model(event: Mapping[str, Any], role: Role) -> bool:
    """Whether this names the model that was asked for. Stop if it names another."""
    message = event.get("message")
    if event.get("type") != "assistant" or not isinstance(message, dict):
        return False
    model = message.get("model")
    if model not in (role.model, _NOT_A_MODEL):
        raise AgentStopped(f"asked for {role.model} but {model} answered")
    return bool(model == role.model)


def _found(claude: Sequence[str]) -> list[str] | None:
    """The command with the whole path of its program, or None. Windows only looks for an .exe
    by itself, and npm installs a .cmd file."""
    found = shutil.which(claude[0])
    return [os.path.abspath(found), *claude[1:]] if found else None


def tells_if_not_started(check: Callable[P, str]) -> Callable[P, str]:
    """For a check of a tool. One that can't be started is a sure problem, unlike one that
    doesn't answer."""
    @functools.wraps(check)
    def checked(*args: P.args, **kwargs: P.kwargs) -> str:
        try:
            return check(*args, **kwargs)
        except NotStarted as error:
            return str(error)
    return checked


@tells_if_not_started
def not_ready(claude: Sequence[str] = ("claude",)) -> str:
    """What stops Claude Code from working here and what to do about it, or nothing.

    Raises:
        NoAnswer: It didn't say.
    """
    command = _found(claude)
    if command is None:
        return "Claude Code isn't installed. Install it and sign in, or pick another droid."
    done = ask_tool([*command, "auth", "status"], clean_environment())
    try:
        signed_in = json.loads(done.stdout)["loggedIn"] if done else None
    except (ValueError, TypeError, KeyError):
        signed_in = None
    if not isinstance(signed_in, bool):
        raise NoAnswer("Claude", "claude auth status")
    return "" if signed_in else "Claude Code is signed out. Run `claude auth login`, or pick another droid."


def problems_in(check: Callable[[], str]) -> list[str]:
    """What a check finds. A run needs a clear yes, so no answer is a problem too."""
    try:
        problem = check()
    except NoAnswer as error:
        return [str(error)]
    return [problem] if problem else []


def ask_tool(
    command: Sequence[str], environment: Mapping[str, str],
) -> subprocess.CompletedProcess[str] | None:
    """Ask an AI's tool about itself. No model is asked. None if it didn't answer.

    Raises:
        NotStarted: It could not be started, so it was never asked.
    """
    if problem := unsafe_for_cmd(command):
        raise NotStarted(command[0], problem)
    try:
        return ask_program(command, env=environment, seconds=_ANSWER_SECONDS)
    except (OSError, ValueError) as error:
        raise NotStarted(command[0], str(error)) from error
    except subprocess.TimeoutExpired:
        return None


def as_typed(command: Sequence[str]) -> str:
    """The program, as a person would type it: by its name alone if that finds it."""
    name = Path(command[0]).stem
    if shutil.which(name) == command[0]:
        return name
    return f'"{command[0]}"' if " " in command[0] else command[0]


def clean_environment() -> dict[str, str]:
    """This process's environment, without the Claude desktop app's settings.

    They change how `claude` signs in, so leaving them out gives the same
    result wherever a run is started from.
    """
    return {
        name: value for name, value in os.environ.items()
        if not name.startswith(("CLAUDE", "ANTHROPIC"))
    }
