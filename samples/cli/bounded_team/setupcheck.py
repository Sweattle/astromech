"""The setup check: is everything ready before any AI is called?

It only looks. It changes nothing, and it lists every problem at once, each
with what to do about it. Fix them and run the same command again.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput

from .agent import clean_environment
from .roles import WORK_BRANCH
from .runlog import Level, RunLog, Speaker

# Where this code is running from.
_THIS_FILE = Path(__file__).resolve()


def path_input(inputs: Mapping[str, str], name: str) -> Path:
    """The file or folder given as `--input name=...`."""
    value = inputs.get(name, "").strip()
    if not value:
        raise PreIssuanceFailure(f"start a new run with --input {name}=<path>")
    return Path(value).resolve()


def open_log(ctx: StageContext) -> RunLog:
    """This run's live log, in the state folder. The run id is its file name."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", ctx.run_id):
        raise PreIssuanceFailure(
            "start a new run with only letters, digits, - and _ in its --run-id")
    return RunLog(path_input(ctx.inputs, "state") / f"{ctx.run_id}.log")


def read_job(inputs: Mapping[str, str]) -> str:
    """The job, in the owner's own words, from the file given as `job`."""
    path = path_input(inputs, "job")
    try:
        job = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise PreIssuanceFailure(f"cannot read the job file {path}: {error}") from error
    if not job:
        raise PreIssuanceFailure(f"the job file {path} is empty: describe the job in it")
    return job


class CheckSetup:
    """The stage. `claude` is the command to run; tests use a pretend one."""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def observe(self, ctx: StageContext) -> str:
        return "not checked"

    def desired(self, ctx: StageContext) -> str | None:
        return None  # nothing is changed, so there is nothing to look for afterwards

    def act(self, ctx: StageContext) -> None:
        work = path_input(ctx.inputs, "work")
        state = path_input(ctx.inputs, "state")
        log = open_log(ctx)
        log.write(Speaker.ASTROMECH, "Checking the setup")

        problems = [
            *_job_problems(ctx.inputs),
            *folder_problems(work, state),
            *git_problems(work),
            *claude_problems(self._claude),
        ]
        for problem in problems:
            log.write(Speaker.ASTROMECH, problem, Level.ERROR)
        if problems:
            # This kind of failure means nothing was started, so the same run
            # can simply be run again.
            raise PreIssuanceFailure("setup is not ready: " + "; ".join(problems))

        commit = head_commit(work)
        log.write(Speaker.ASTROMECH, f"Setup is ready. The work copy is at {commit[:7]}")
        ctx.record_output(StageOutput(text=f"work copy at {commit}"))


def claude_problems(claude: Sequence[str]) -> list[str]:
    answer = _run([*claude, "auth", "status"])
    try:
        signed_in = json.loads(answer)["loggedIn"] is True
    except (ValueError, TypeError, KeyError):
        return ["the claude command gave no answer: check that it is installed"]
    return [] if signed_in else ["Claude is signed out: run `claude auth login`"]


def _job_problems(inputs: Mapping[str, str]) -> list[str]:
    try:
        read_job(inputs)
    except PreIssuanceFailure as error:
        return [str(error)]
    return []


def folder_problems(work: Path, state: Path) -> list[str]:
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


def head_commit(work: Path) -> str:
    """The commit the work copy is at, or nothing if Git can't say."""
    return _run(["git", "rev-parse", "--verify", "HEAD"], work)


def on_server(work: Path, branch: str) -> str:
    """The commit a branch is at on the server right now, or nothing if we can't ask."""
    return _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"], work).split("\t")[0]


def git_problems(work: Path) -> list[str]:
    """What stops the work copy from being a clean copy of the branch work starts from."""
    if not (work / ".git").exists():
        return [f"{work} is not a Git copy: check the work input"]

    problems = []
    if _run(["git", "status", "--porcelain"], work):
        problems.append("the work copy has changes that aren't committed: "
                        "commit them or put them aside")
    head = head_commit(work)
    latest = _run(["git", "rev-parse", "--verify", f"origin/{WORK_BRANCH}"], work)
    if not head or head != latest:
        problems.append(f"the work copy is not at the latest {WORK_BRANCH} it has downloaded: "
                        f"switch it to origin/{WORK_BRANCH}")
    if not _run(["git", "config", "--local", "user.email"], work):
        problems.append("the work copy has no Git identity of its own, so commits "
                        "would use this computer's default: set user.name and "
                        "user.email in it")
    return problems


def git_ignores(work: Path, path: str) -> bool:
    """Whether Git ignores this file, so `git status` would never mention it."""
    try:
        done = subprocess.run(
            ["git", "check-ignore", "--quiet", "--", path], cwd=work,
            env=clean_environment(), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PreIssuanceFailure(f"could not ask Git about {path}: {error}") from error
    if done.returncode not in (0, 1):  # 0 is yes, 1 is no
        raise PreIssuanceFailure(f"Git could not say whether it ignores {path}")
    return done.returncode == 0


def _run(command: Sequence[str], folder: Path | None = None) -> str:
    """What the command printed, or nothing if it could not be run."""
    try:
        done = subprocess.run(
            command, cwd=folder, env=clean_environment(), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip()
