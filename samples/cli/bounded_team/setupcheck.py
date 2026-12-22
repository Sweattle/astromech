"""The setup check: is everything ready before any AI is called?

It only looks. It changes nothing, and it lists every problem at once, each
with what to do about it. Fix them and run the same command again.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput

from .runlog import Level, RunLog, Speaker

# Where this code is running from.
_THIS_FILE = Path(__file__).resolve()


def folder_input(inputs: Mapping[str, str], name: str) -> Path:
    """The folder given as `--input name=...`."""
    value = inputs.get(name, "").strip()
    if not value:
        raise PreIssuanceFailure(f"start a new run with --input {name}=<folder>")
    return Path(value).resolve()


def open_log(ctx: StageContext) -> RunLog:
    """This run's live log, in the state folder. The run id is its file name."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", ctx.run_id):
        raise PreIssuanceFailure(
            "start a new run with only letters, digits, - and _ in its --run-id")
    return RunLog(folder_input(ctx.inputs, "state") / f"{ctx.run_id}.log")


class CheckSetup:
    """The stage. `claude` is the command to run; tests use a pretend one."""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def observe(self, ctx: StageContext) -> str:
        return "not checked"

    def desired(self, ctx: StageContext) -> str | None:
        return None  # nothing is changed, so there is nothing to look for afterwards

    def act(self, ctx: StageContext) -> None:
        work = folder_input(ctx.inputs, "work")
        state = folder_input(ctx.inputs, "state")
        log = open_log(ctx)
        log.write(Speaker.ASTROMECH, "Checking the setup")

        problems = [
            *_folder_problems(work, state),
            *_git_problems(work),
            *self._claude_problems(),
        ]
        for problem in problems:
            log.write(Speaker.ASTROMECH, problem, Level.ERROR)
        if problems:
            # This kind of failure means nothing was started, so the same run
            # can simply be run again.
            raise PreIssuanceFailure("setup is not ready: " + "; ".join(problems))

        commit = _run(["git", "rev-parse", "HEAD"], work)
        log.write(Speaker.ASTROMECH, f"Setup is ready. The work copy is at {commit[:7]}")
        ctx.record_output(StageOutput(text=f"work copy at {commit}"))

    def _claude_problems(self) -> list[str]:
        answer = _run([*self._claude, "auth", "status"])
        try:
            signed_in = json.loads(answer)["loggedIn"] is True
        except (ValueError, TypeError, KeyError):
            return ["the claude command gave no answer: check that it is installed"]
        return [] if signed_in else ["Claude is signed out: run `claude auth login`"]


def _folder_problems(work: Path, state: Path) -> list[str]:
    problems = []
    if _THIS_FILE.is_relative_to(work):
        problems.append(
            "this runbook is running from inside the work copy, where the agents "
            "could change it: run it from the other copy")
    if state.is_relative_to(work):
        problems.append(
            "the state folder is inside the work copy, where the agents could "
            "change it: move it out")
    return problems


def _git_problems(work: Path) -> list[str]:
    if not (work / ".git").exists():
        return [f"{work} is not a Git copy: check the work input"]

    problems = []
    if _run(["git", "status", "--porcelain"], work):
        problems.append("the work copy has changes that aren't committed: "
                        "commit them or put them aside")
    head = _run(["git", "rev-parse", "--verify", "HEAD"], work)
    main = _run(["git", "rev-parse", "--verify", "origin/main"], work)
    if not head or head != main:
        problems.append("the work copy is not at the latest main it has downloaded: "
                        "switch it to origin/main")
    if not _run(["git", "config", "--local", "user.email"], work):
        problems.append("the work copy has no Git identity of its own, so commits "
                        "would use this computer's default: set user.name and "
                        "user.email in it")
    return problems


def _run(command: Sequence[str], folder: Path | None = None) -> str:
    """What the command printed, or nothing if it could not be run."""
    # The Claude desktop app sets variables that change how `claude` signs in.
    # Leave them out, so the answer is the same wherever this is run from.
    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("CLAUDE", "ANTHROPIC"))
    }
    try:
        done = subprocess.run(
            command, cwd=folder, env=environment, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip()
