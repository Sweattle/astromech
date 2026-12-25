"""Asks one AI agent for one answer, in a fixed format.

Every call is a fresh `claude` process that remembers nothing from any other.
What the agent does goes into the live log as it happens.

Two things can go wrong, and they are kept apart:

* BadAnswer: the agent finished, but its answer can't be used. Worth asking again.
* AgentStopped: it could not finish (signed out, usage limit, out of time).
  Asking again would only fail again, so the run stops.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agentlog import EXPLAIN, AgentLog
from .runlog import RunLog, Speaker

# Claude Code signs some of its own notices with this instead of a model name.
_NOT_A_MODEL = "<synthetic>"


class BadAnswer(Exception):
    """The agent's answer is missing or can't be used."""


class AgentStopped(Exception):
    """The agent could not finish."""


@dataclass(frozen=True)
class Role:
    """One kind of agent: who it is, and the limits it works under."""

    speaker: Speaker
    model: str  # an exact version, never a nickname such as "opus"
    effort: str
    tools: tuple[str, ...]  # the only tools it is given
    minutes: float  # how long one call may take
    dollars: float  # the most one call may spend, at list price


def ask(
    role: Role,
    prompt: str,
    answer_format: Mapping[str, Any],
    *,
    folder: Path,
    log: RunLog,
    claude: Sequence[str] = ("claude",),
) -> dict[str, Any]:
    """Run the agent in `folder` and return its answer.

    `answer_format` is a JSON Schema. It controls the shape of the answer, not
    whether the answer makes sense: the caller must check that itself.
    """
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
        prompt = f"{prompt}\n\n{EXPLAIN}"
        # Nobody is there to say yes to each edit. This says yes to edits in
        # `folder` only: anywhere else, and Git's own files, are still refused.
        command += ["--permission-mode", "acceptEdits"]
    result, model_named = _run(command, prompt, role, folder, log)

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


def _run(
    command: Sequence[str], prompt: str, role: Role, folder: Path, log: RunLog,
) -> tuple[dict[str, Any], bool]:
    """Run the command to its end.

    Returns the last thing it reports, and whether it named the model we asked for.
    """
    name = role.speaker.value
    agent_log = AgentLog(log, role.speaker, folder)
    result: dict[str, Any] | None = None
    model_named = False
    out_of_time = threading.Event()

    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(
                command, cwd=folder, env=clean_environment(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                text=True, encoding="utf-8", errors="replace")
        except OSError as error:
            raise AgentStopped(f"could not start the {name}: {error}") from error

        def stop() -> None:
            out_of_time.set()
            process.kill()

        timer = threading.Timer(role.minutes * 60, stop)
        timer.start()
        try:
            assert process.stdin is not None and process.stdout is not None
            try:
                process.stdin.write(prompt)
                process.stdin.close()
            except OSError:
                pass  # it has already ended; the reason is worked out below
            for line in process.stdout:
                agent_log.add(line)
                event = _read(line)
                model_named = _check_model(event, role) or model_named
                if event.get("type") == "result":
                    result = event
            process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()

        if out_of_time.is_set():
            raise AgentStopped(f"the {name} ran past its {role.minutes:g} minutes")
        if result is None:
            errors.seek(0)
            said = errors.read().decode("utf-8", "replace").strip().splitlines()
            raise AgentStopped(f"the {name} ended without reporting back: "
                               f"{said[-1] if said else 'it gave no reason'}")
    return result, model_named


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


def clean_environment() -> dict[str, str]:
    """This process's environment, without the Claude desktop app's settings.

    They change how `claude` signs in, so leaving them out gives the same
    result wherever a run is started from.
    """
    return {
        name: value for name, value in os.environ.items()
        if not name.startswith(("CLAUDE", "ANTHROPIC"))
    }
