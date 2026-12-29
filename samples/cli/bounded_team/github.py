"""Opens and merges the pull request on GitHub, with the `gh` command."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astromech.operations import PreIssuanceFailure

from .agent import clean_environment
from .hosts import CHANGED, CLOSED, PullRequest, Standing

_FINE = {"SUCCESS", "NEUTRAL", "SKIPPED"}
# GitHub needs a moment before it lists a new pull request's checks.
_A_MOMENT = timedelta(minutes=1)


class GitHub:
    """GitHub. `gh` reads which repo it is from the work copy."""

    name = "GitHub"
    sign_in = "gh auth login"
    longest: int | None = 65_536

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

    def standing(self, url: str, commit: str) -> Standing:
        done = self._run("pr", "view", url, "--json",
                         "state,mergeable,headRefOid,createdAt,statusCheckRollup")
        try:
            if done.returncode:
                raise ValueError(done.stderr.strip())
            return _standing(json.loads(done.stdout), commit)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise PreIssuanceFailure(
                f"could not ask GitHub about the pull request: {error}") from error

    def others(self, into: str, url: str) -> list[str]:
        done = self._run("pr", "list", "--base", into, "--state", "open", "--json", "url,title")
        try:
            if done.returncode:
                raise ValueError(done.stderr.strip())
            return [f"{found['title']} ({found['url']})"
                    for found in json.loads(done.stdout) if found["url"] != url]
        except (ValueError, KeyError, TypeError) as error:
            raise PreIssuanceFailure(
                f"could not ask GitHub for pull requests: {error}") from error

    def merge(self, url: str, commit: str) -> None:
        done = self._run("pr", "merge", url, "--merge", "--match-head-commit", commit)
        if done.returncode:
            raise PreIssuanceFailure(
                f"GitHub did not merge the pull request: {done.stderr.strip()}")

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


def _standing(found: Mapping[str, Any], commit: str) -> Standing:
    if found["state"] == "MERGED":
        return Standing(merged=True)
    if found["state"] != "OPEN":
        return Standing(problem=CLOSED)
    if found["headRefOid"] != commit:
        return Standing(problem=CHANGED)
    if found["mergeable"] == "CONFLICTING":
        return Standing(problem="the pull request clashes with newer changes, so GitHub "
                                "can't merge it")
    failed, going = [], []
    checks = found["statusCheckRollup"] or []
    for check in checks:
        # A check has a status and then a conclusion. An older kind only has a state.
        name = check.get("name") or check.get("context") or "a check"
        if check.get("status", "COMPLETED") != "COMPLETED" or (
                check.get("state") in ("PENDING", "EXPECTED")):
            going.append(name)
        elif (check.get("conclusion") or check.get("state")) not in _FINE:
            failed.append(name)
    if failed:
        return Standing(problem=f"GitHub's checks failed: {', '.join(failed)}")
    if going:
        return Standing(problem=f"GitHub's checks are still running: {', '.join(going)}",
                        waiting=True)
    opened = datetime.fromisoformat(found["createdAt"])
    new = datetime.now(timezone.utc) - opened < _A_MOMENT
    if found["mergeable"] != "MERGEABLE" or (not checks and new):
        return Standing(problem="GitHub is still getting the pull request ready", waiting=True)
    return Standing(checks="GitHub's checks passed." if checks
                    else "This project has no checks on GitHub.")
