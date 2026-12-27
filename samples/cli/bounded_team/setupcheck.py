"""The setup check: is everything ready before any AI is called?

It clears away what the last job left in the work copy, keeping it on a branch,
and brings the copy up to date. It changes nothing else. It lists every
problem at once, each with what to do about it. Fix them and run the same
command again.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from astromech.models import Parameter
from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput

from .agent import CLAUDE_CODE, clean_environment
from .candidate import set_aside
from .clilog import forget_older
from .roles import CREWS, crew, plain_model
from .runlog import Level, RunLog, Speaker
from .vendors import vendor

# The parameters that all three runbooks have.
WORK = Parameter("work", "The agents' own copy of the project", required=True)
STATE = Parameter("state", "The folder for the team's files: specs, records and logs",
                  required=True)

# Where this code is running from.
_THIS_FILE = Path(__file__).resolve()


def path_parameter(parameters: Mapping[str, str], name: str) -> Path:
    """The file or folder given as `--parameter name=...`."""
    value = parameters.get(name, "").strip()
    if not value:
        raise PreIssuanceFailure(f"start a new run with --parameter {name}=<path>")
    return Path(value).resolve()


def text_parameter(parameters: Mapping[str, str], name: str) -> str:
    """The text given as `--parameter name=...`."""
    value = parameters.get(name, "").strip()
    if not value:
        raise PreIssuanceFailure(f"start a new run with --parameter {name}=<something>")
    return value


def open_log(ctx: StageContext) -> RunLog:
    """This run's live log, in the state folder. The run id is its file name."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", ctx.run_id):
        raise PreIssuanceFailure(
            "start a new run with only letters, digits, - and _ in its --run-id")
    return RunLog(path_parameter(ctx.parameters, "state") / f"{ctx.run_id}.log")


def read_job(parameters: Mapping[str, str]) -> str:
    """The job, in the owner's own words, from the file given as `job`."""
    path = path_parameter(parameters, "job")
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
        from .lens_temper import setup_problems

        work = path_parameter(ctx.parameters, "work")
        state = path_parameter(ctx.parameters, "state")
        repo, branch = (text_parameter(ctx.parameters, name) for name in ("repo", "branch"))
        log = open_log(ctx)
        forget_older(state, ctx.run_id)  # CLI streams are kept for the latest job only

        lens_problems = setup_problems(ctx.parameters)
        problems = [
            *_job_problems(ctx.parameters),
            *lens_problems,
            *get_ready(work, state, repo, branch, log),
        ]
        if not lens_problems:
            problems.extend(_crew_problems(ctx.parameters, self._claude, log))
        for problem in problems:
            log.write(Speaker.ASTROMECH, problem, Level.ERROR)
        if problems:
            # This kind of failure means nothing was started, so the same run
            # can simply be run again.
            raise PreIssuanceFailure("setup is not ready: " + "; ".join(problems))

        commit = head_commit(work)
        ctx.record_output(StageOutput(text=f"work copy at {commit}"))


def ai_problems(models: str, claude: Sequence[str]) -> list[str]:
    """What stops the AI that does the work, whichever that is. If none is named, it is
    Claude Code."""
    if ai := vendor(models):
        return ai.problems(claude)
    return [f"there is no AI called {models}: pick {' or '.join(CREWS)}"]


def team_problems(wanted: Mapping[str, Sequence[str]], claude: Sequence[str]) -> list[str]:
    """What stops these AIs, or else the models that each of them should use."""
    return ([problem for ai in wanted for problem in ai_problems(ai, claude)]
            or [problem for ai, models in wanted.items()
                for problem in unknown_models(ai, models)])


def unknown_models(models: str, wanted: Sequence[str]) -> list[str]:
    """The models this person doesn't have, by the AI's own list. Claude Code has no list."""
    ai = vendor(models)
    return ai.unknown_models(wanted) if ai else []


def _crew_problems(parameters: Mapping[str, str], claude: Sequence[str],
                   log: RunLog) -> list[str]:
    """What stops the AIs that do the work, or the models that were set. The log says which
    will be used."""
    models = parameters.get("models") or CLAUDE_CODE
    try:
        team = crew(models, parameters.get("crew", ""))
    except PreIssuanceFailure as error:
        return [str(error)]
    using = [(role.speaker.value, role) for role in (team.planner, *team.team)]
    if parameters.get("lens-temper", "").strip():
        using.append(("Lens Temper", team.lens_reviewer))
    wanted: dict[str, list[str]] = {}
    for _, role in using:
        wanted.setdefault(role.models, []).append(role.model)
    if problems := team_problems(wanted, claude):
        return problems
    log.write(Speaker.ASTROMECH,
              "Models: " + ", ".join(f"{who} {role.model}" for who, role in using))
    same = [role.speaker.value for role in (team.enforcer, team.code_reviewer)
            if plain_model(role) == plain_model(team.coder)]
    if same:
        log.write(Speaker.ASTROMECH, f"The Coder has the same model as the {' and the '.join(same)}"
                  ", so they are more likely to miss the same things", Level.WARNING)
    return []


def _job_problems(parameters: Mapping[str, str]) -> list[str]:
    try:
        read_job(parameters)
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


def get_ready(work: Path, state: Path, repo: str, branch: str, log: RunLog) -> list[str]:
    """Get the work copy ready for a new job, and return what stops it from being so."""
    problems = [*folder_problems(work, state), *repo_problems(work, repo)]
    if not problems and (work / ".git").exists():
        kept = set_aside(work)
        if kept:
            log.write(Speaker.ASTROMECH, "The work copy still had an earlier job's code. It is "
                                         f"kept there, on the branch {kept}")
        problems = get_latest(work, branch)
    return [*problems, *git_problems(work, branch)]


def repo_problems(work: Path, repo: str) -> list[str]:
    """Whether the work copy is a copy of some other project. `repo` is a full
    address: a short name would mean guessing who hosts it."""
    if not (work / ".git").exists():
        return []  # git_problems says so
    origin, repo = (re.sub(r"^(https?://)[^/@]*@", r"\1", text)  # leave out a user name
                    for text in (_run(["git", "remote", "get-url", "origin"], work), repo))
    given, wanted = (text.replace("\\", "/").rstrip("/").removesuffix(".git").lower()
                     for text in (origin, repo))
    if given == wanted:
        return []
    return [f"the work copy is a copy of {origin or 'nothing'}, not of {repo}: check the work "
            "and repo parameters"]


def get_latest(work: Path, branch: str) -> list[str]:
    """Bring a clean work copy up to date. It only ever moves forward, so a commit
    that isn't in the branch is never left behind."""
    if not (work / ".git").exists() or _run(["git", "status", "--porcelain"], work):
        return []  # git_problems says so
    latest = f"refs/remotes/origin/{branch}"
    if not _worked(["git", "fetch", "--quiet", "origin",
                    f"+refs/heads/{branch}:{latest}"], work):
        return [f"could not get the latest {branch}: check the branch parameter and the network"]
    if (head_commit(work) != _run(["git", "rev-parse", "--verify", latest], work)
            and _worked(["git", "merge-base", "--is-ancestor", "HEAD", latest], work)):
        _worked(["git", "switch", "--quiet", "--detach", latest], work)
    return []  # if it didn't move, git_problems says so


def git_problems(work: Path, branch: str) -> list[str]:
    """What stops the work copy from being a clean copy of the branch."""
    if not (work / ".git").exists():
        return [f"{work} is not a Git copy: check the work parameter"]

    problems = []
    if _run(["git", "status", "--porcelain"], work):
        problems.append("the work copy has changes that aren't committed: "
                        "commit them or put them aside")
    head = head_commit(work)
    latest = _run(["git", "rev-parse", "--verify", f"refs/remotes/origin/{branch}"], work)
    if not head or head != latest:
        problems.append(f"the work copy is not at the latest {branch} it has downloaded: "
                        f"switch it to origin/{branch}")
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
    done = _finish(command, folder)
    return done.stdout.strip() if done else ""


def _worked(command: Sequence[str], folder: Path) -> bool:
    done = _finish(command, folder)
    return done is not None and done.returncode == 0


def _finish(
    command: Sequence[str], folder: Path | None,
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            command, cwd=folder, env={**clean_environment(), "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
