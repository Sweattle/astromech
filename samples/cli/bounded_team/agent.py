"""Asks one AI agent for one answer, in a fixed format.

Every call is a fresh process that remembers nothing from any other. It is Claude
Code or, for a role that says so, Codex, Grok or Gemini: see codex.py, grok.py and
gemini.py for what those do differently.
What the agent does goes into the live log as it happens.

Two things can go wrong, and they are kept apart:

* BadAnswer: the agent finished, but its answer can't be used. Worth asking again.
* AgentStopped: it could not finish (signed out, usage limit, out of time).
  Asking again would only fail again, so the run stops.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from io import TextIOWrapper
from pathlib import Path
from typing import Any

from . import usage as tokens_used
from .agentlog import EXPLAIN, KEEP_POSTED, AgentLog
from .runlog import RunLog, Speaker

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
# The panel asks now and then, and may have no window of its own.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_asking: set[subprocess.Popen[str]] = set()  # the tools that haven't answered yet

# The AIs that can do the work, as a runbook's `models` parameter and the contract say it.
CLAUDE_CODE = "ClaudeCode"
CODEX = "Codex"
GROK = "Grok"
GEMINI = "Gemini"
_NAMES = {CLAUDE_CODE: "Claude Code", CODEX: "Codex", GROK: "Grok", GEMINI: "Gemini"}


class BadAnswer(Exception):
    """The agent's answer is missing or can't be used."""


class AgentStopped(Exception):
    """The agent could not finish."""


class NoAnswer(Exception):
    """The AI's tool didn't say whether it is signed in. That isn't a no: it may be offline."""

    def __init__(self, name: str, command: str) -> None:
        super().__init__(f"could not check whether {name} is signed in: check the network, "
                         f"then run `{command}` to see what it says")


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


def ask(
    role: Role,
    prompt: str,
    answer_format: Mapping[str, Any],
    *,
    folder: Path,
    log: RunLog,
    attempt: int | None = None,
    spent: Callable[[float], None] = lambda dollars: None,
    used: Callable[[int], None] = lambda tokens: None,
    claude: Sequence[str] = ("claude",),
) -> dict[str, Any]:
    """Run the agent in `folder` and return its answer.

    `answer_format` is a JSON Schema. It controls the shape of the answer, not
    whether the answer makes sense: the caller must check that itself.

    However the call ends, the log gets the tokens it used and, in Build, which
    attempt it was. `spent` is told what it cost, if Claude Code says, and `used` how
    many tokens any other AI used, without what it had read before.
    """
    if role.progress:
        prompt = f"{prompt}\n\n{EXPLAIN if 'Edit' in role.tools else KEEP_POSTED}"
    if role.models == CODEX:
        return _ask_codex(role, prompt, answer_format, folder, log, attempt, used)
    if role.models in (GROK, GEMINI):
        return _ask_counted(role, prompt, answer_format, folder, log, attempt, used)
    if role.models != CLAUDE_CODE:
        raise AgentStopped(f"there is no AI called {role.models}")
    command = [
        *claude, "-p",
        "--model", role.model, "--effort", role.effort,
        "--tools", ",".join(role.tools),
        "--max-budget-usd", str(role.dollars),
        "--json-schema", json.dumps(answer_format),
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
        model_named = _run(command, prompt, role, folder, log, results)
    finally:
        _log_tokens(log, role, attempt, results[-1] if results else None)
        cost = results[-1].get("total_cost_usd") if results else None
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0:
            spent(cost)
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


def _ask_codex(
    role: Role, prompt: str, answer_format: Mapping[str, Any], folder: Path, log: RunLog,
    attempt: int | None, used: Callable[[int], None],
) -> dict[str, Any]:
    from . import codex  # it uses this module

    counted: dict[str, Any] = {}
    try:
        answer, usage, problem = codex.ask(role, prompt, answer_format, folder=folder, log=log)
        # Its input count holds what it had read before too.
        everything, before = usage.get("input_tokens"), usage.get("cached_input_tokens")
        kept = usage.get("cache_write_input_tokens")
        if type(everything) is int and type(before) is int:
            counted["input_tokens"] = everything - before - (kept if type(kept) is int else 0)
        counted |= {"cache_read_input_tokens": before,
                    "cache_creation_input_tokens": kept,
                    "output_tokens": usage.get("output_tokens")}
    finally:
        _log_tokens(log, role, attempt, {"usage": counted})
    used(_count(counted, _NEW))
    if answer is None:
        raise BadAnswer(problem)
    return answer


def _ask_counted(
    role: Role, prompt: str, answer_format: Mapping[str, Any], folder: Path, log: RunLog,
    attempt: int | None, used: Callable[[int], None],
) -> dict[str, Any]:
    from . import gemini, grok  # they use this module

    ask_it = gemini.ask if role.models == GEMINI else grok.ask
    results: list[dict[str, Any]] = []
    try:
        return ask_it(role, prompt, answer_format, folder=folder, log=log, results=results)
    finally:  # a call that failed has used tokens too
        result = results[-1] if results else {}
        _log_tokens(log, role, attempt, result)
        usage = result.get("usage")
        if isinstance(usage, dict) and (new := _count(usage, _NEW)):
            used(new)


# What counts as new: everything but what came from the cache.
_NEW = ("input_tokens", "cache_creation_input_tokens", "output_tokens")


def _count(usage: Mapping[str, Any], names: Sequence[str]) -> int:
    counts = [usage.get(name) for name in names]
    return sum(one for one in counts if type(one) is int and one > 0)


def _log_tokens(
    log: RunLog, role: Role, attempt: int | None,
    result: Mapping[str, Any] | None,
) -> None:
    """Write down the tokens a call used, for the log and the panel. In the log, a
    count we don't have is never a 0."""
    usage = result.get("usage") if result else None
    if not isinstance(usage, dict):
        usage = {}
    cached = _count(usage, ["cache_read_input_tokens"])
    if new := _count(usage, _NEW):
        tokens_used.add(log, role.speaker, new=new, cached=cached,
                        read=cached + _count(usage, _NEW[:2]))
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
    tokens = (f"{_NAMES[role.models]} reported no token counts" if missing == len(_COUNTS)
              else ", ".join(counts))
    which = "" if attempt is None else f", attempt {attempt}"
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
        event = _read(line)
        model_named = _check_model(event, role) or model_named
        if event.get("type") == "result":
            results.append(event)

    said = run_agent(command, prompt, role, folder, add, clean_environment())
    if not results:
        raise AgentStopped(f"the {role.speaker.value} ended without reporting back: "
                           f"{said or 'it gave no reason'}")
    return model_named


def run_agent(
    command: Sequence[str], prompt: str, role: Role, folder: Path,
    add: Callable[[str], None], environment: Mapping[str, str],
) -> str:
    """Run the command to its end, giving `add` each line it prints as it arrives.
    Returns the last thing it said about what went wrong, usually nothing."""
    name = role.speaker.value
    out_of_time = threading.Event()

    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(
                command, cwd=folder, env=environment,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                text=True, encoding="utf-8", errors="replace",
                start_new_session=True)  # so `_end` can find all of it. Ignored on Windows
        except OSError as error:
            raise AgentStopped(f"could not start the {name}: {error}") from error

        def stop() -> None:
            out_of_time.set()
            _end(process)

        timer = threading.Timer(role.minutes * 60, stop)
        timer.start()
        try:
            assert process.stdin is not None and process.stdout is not None
            try:
                if not role.progress and isinstance(process.stdin, TextIOWrapper):
                    process.stdin.reconfigure(newline="\n")
                process.stdin.write(prompt)
                process.stdin.close()
            except OSError:
                pass  # it has already ended; the reason is worked out below
            for line in process.stdout:
                if out_of_time.is_set():
                    break  # too late to count
                add(line)
            process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                _end(process)
                process.wait()

        if out_of_time.is_set():
            raise AgentStopped(f"the {name} ran past its {role.minutes:g} minutes")
        errors.seek(0)
        said = errors.read().decode("utf-8", "replace").strip().splitlines()
    return said[-1] if said else ""


def _end(process: subprocess.Popen[str]) -> None:
    """End the agent and everything it started. Ending only the first process can leave
    the others working, and changing files. (Astromech's own ProcessTree can't be given a
    prompt.)"""
    with suppress(OSError):
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False, creationflags=_NO_WINDOW)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    process.kill()  # in case that didn't work


def _read(line: str) -> dict[str, Any]:
    """One line of the agent's output, or nothing if it can't be read."""
    try:
        event = json.loads(line)
    except ValueError:
        return {}
    return event if isinstance(event, dict) else {}


def _check_model(event: Mapping[str, Any], role: Role) -> bool:
    """Whether this names the model that was asked for. Stop if it names another."""
    message = event.get("message")
    if event.get("type") != "assistant" or not isinstance(message, dict):
        return False
    model = message.get("model")
    if model not in (role.model, _NOT_A_MODEL):
        raise AgentStopped(f"asked for {role.model} but {model} answered")
    return bool(model == role.model)


def not_ready(claude: Sequence[str] = ("claude",)) -> str:
    """What stops Claude Code from working here and what to do about it, or nothing.

    Raises:
        NoAnswer: It didn't say.
    """
    if shutil.which(claude[0]) is None:
        return "Claude Code isn't installed: install it and sign in, or pick another AI"
    done = ask_tool([*claude, "auth", "status"], clean_environment())
    try:
        signed_in = json.loads(done.stdout)["loggedIn"] if done else None
    except (ValueError, TypeError, KeyError):
        signed_in = None
    if not isinstance(signed_in, bool):
        raise NoAnswer("Claude", "claude auth status")
    return "" if signed_in else "Claude is signed out: run `claude auth login`"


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
    """Ask an AI's tool about itself. No model is asked. None if it didn't answer."""
    try:
        process = subprocess.Popen(
            command, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            start_new_session=True, creationflags=_NO_WINDOW)
    except OSError:
        return None
    _asking.add(process)
    try:
        said, errors = process.communicate(timeout=_ANSWER_SECONDS)
    except subprocess.TimeoutExpired:
        # All of it: what a .cmd file started would go on, and keep us waiting too.
        _end(process)
        with suppress(subprocess.TimeoutExpired):
            process.communicate(timeout=5)
        return None
    finally:
        _asking.discard(process)
    return subprocess.CompletedProcess(command, process.returncode, said, errors)


@atexit.register
def _stop_asking() -> None:
    """The panel can close while a tool is still thinking. Don't leave it behind."""
    for process in list(_asking):
        _end(process)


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
