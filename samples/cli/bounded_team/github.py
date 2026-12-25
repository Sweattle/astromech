"""Opens the pull request, with the `gh` command. It never merges anything."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from astromech.operations import PreIssuanceFailure

from .agent import clean_environment


@dataclass(frozen=True)
class PullRequest:
    url: str
    state: str  # OPEN, CLOSED or MERGED
    commit: str


def signed_in(gh: Sequence[str], work: Path) -> bool:
    return _run([*gh, "auth", "status"], work).returncode == 0


def find(gh: Sequence[str], work: Path, branch: str) -> list[PullRequest]:
    """Every pull request ever made from this branch."""
    done = _run([*gh, "pr", "list", "--head", branch, "--state", "all",
                 "--json", "url,state,headRefOid"], work)
    try:
        if done.returncode:
            raise ValueError(done.stderr.strip())
        return [PullRequest(found["url"], found["state"], found["headRefOid"])
                for found in json.loads(done.stdout)]
    except (ValueError, KeyError, TypeError) as error:
        raise PreIssuanceFailure(f"could not ask GitHub for pull requests: {error}") from error


def create(gh: Sequence[str], work: Path, *, branch: str, into: str, title: str,
           body: str) -> str:
    """Open it and return its address."""
    done = _run([*gh, "pr", "create", "--head", branch, "--base", into, "--title", title,
                 "--body-file", "-"], work, body)
    if done.returncode:
        raise PreIssuanceFailure(f"GitHub did not open the pull request: {done.stderr.strip()}")
    return done.stdout.strip()


def _run(command: Sequence[str], work: Path, text: str = "") -> subprocess.CompletedProcess[str]:
    env = {**clean_environment(), "GH_PROMPT_DISABLED": "1"}
    try:
        return subprocess.run(command, cwd=work, env=env, input=text, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        # Opening is safe to try again: the next try looks for one first.
        raise PreIssuanceFailure(f"could not run gh: {error}") from error
