"""Opens the pull request on GitHub, with the `gh` command. It never merges anything."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

from astromech.operations import PreIssuanceFailure

from .agent import clean_environment
from .hosts import PullRequest


class GitHub:
    """GitHub. `gh` reads which repo it is from the work copy."""

    name = "GitHub"
    sign_in = "gh auth login"
    longest: int | None = None

    def __init__(self, gh: Sequence[str], work: Path) -> None:
        self._gh = tuple(gh)
        self._work = work

    def signed_in(self) -> bool:
        return self._run("auth", "status").returncode == 0

    def find(self, branch: str) -> list[PullRequest]:
        done = self._run("pr", "list", "--head", branch, "--state", "all",
                         "--json", "url,state,headRefOid")
        try:
            if done.returncode:
                raise ValueError(done.stderr.strip())
            return [PullRequest(found["url"], found["state"] == "OPEN", found["headRefOid"])
                    for found in json.loads(done.stdout)]
        except (ValueError, KeyError, TypeError) as error:
            raise PreIssuanceFailure(
                f"could not ask GitHub for pull requests: {error}") from error

    def create(self, *, branch: str, into: str, title: str, body: str) -> str:
        done = self._run("pr", "create", "--head", branch, "--base", into, "--title", title,
                         "--body-file", "-", text=body)
        if done.returncode:
            raise PreIssuanceFailure(
                f"GitHub did not open the pull request: {done.stderr.strip()}")
        return done.stdout.strip()

    def _run(self, *command: str, text: str = "") -> subprocess.CompletedProcess[str]:
        env = {**clean_environment(), "GH_PROMPT_DISABLED": "1"}
        try:
            return subprocess.run(
                [*self._gh, *command], cwd=self._work, env=env, input=text,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            # Opening is safe to try again: the next try looks for one first.
            raise PreIssuanceFailure(f"could not run gh: {error}") from error
