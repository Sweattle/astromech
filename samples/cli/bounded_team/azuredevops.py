"""Opens the pull request on Azure DevOps. It never merges anything.

It asks Azure DevOps directly, signed in as whoever ran `az login`. The words an
AI wrote go in the request itself, never on a command line, where `az` on
Windows could take part of them for a command.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit

from astromech.operations import PreIssuanceFailure

from .agent import clean_environment
from .hosts import PullRequest

# What `az` calls Azure DevOps when it is asked for a token.
_AZURE_DEVOPS = "499b84ac-1321-427f-aa17-267ca6975798"
_SSH = re.compile(r"(?:ssh://)?[^@/]+@(?:ssh\.dev\.azure\.com|vs-ssh\.visualstudio\.com)"
                  r"[:/]v3/([^/]+)/([^/]+)/([^/]+)/?")


def read_address(repo: str) -> tuple[str, str, str] | None:
    """The organization, project and repo in an Azure DevOps address, or None if it
    is somewhere else."""
    ssh = _SSH.fullmatch(repo.strip())
    if ssh:
        return unquote(ssh[1]), unquote(ssh[2]), unquote(ssh[3])
    try:
        address = urlsplit(repo.strip())
        host = (address.hostname or "").lower()
    except ValueError:
        return None
    parts = [unquote(part) for part in address.path.split("/") if part]
    if host == "dev.azure.com" and parts:
        organization, *parts = parts
    elif host.endswith(".visualstudio.com"):
        organization = host.removesuffix(".visualstudio.com")
        if parts[:1] == ["DefaultCollection"]:
            parts = parts[1:]
    else:
        return None
    if len(parts) == 2 and parts[0] == "_git":  # the project's own repo, named after it
        return organization, parts[1], parts[1]
    if len(parts) == 3 and parts[1] == "_git":
        return organization, parts[0], parts[2]
    raise PreIssuanceFailure(
        f"{repo} is not the address of an Azure DevOps repo. It looks like "
        "https://dev.azure.com/<organization>/<project>/_git/<repo>")


class AzureDevOps:
    """One repo on Azure DevOps."""

    name = "Azure DevOps"
    sign_in = "az login"
    longest: int | None = 4000

    def __init__(self, az: Sequence[str], address: tuple[str, str, str]) -> None:
        self._az = tuple(az)
        organization, project, repo = (quote(part, safe="") for part in address)
        # Always this host, so the token is never sent anywhere else.
        self._project = f"https://dev.azure.com/{organization}/{project}"
        self._repo = repo

    def signed_in(self) -> bool:
        return bool(self._token())

    def find(self, branch: str) -> list[PullRequest]:
        found = self._ask("could not ask Azure DevOps for pull requests", {
            "searchCriteria.sourceRefName": f"refs/heads/{branch}",
            "searchCriteria.status": "all"})
        try:
            return [PullRequest(self._page(one), one["status"] == "active",
                                (one.get("lastMergeSourceCommit") or {}).get("commitId", ""))
                    for one in found["value"]]
        except (KeyError, TypeError, AttributeError) as error:
            raise PreIssuanceFailure(
                f"Azure DevOps gave an answer that makes no sense: {error}") from error

    def create(self, *, branch: str, into: str, title: str, body: str) -> str:
        made = self._ask("Azure DevOps did not open the pull request", {}, {
            "sourceRefName": f"refs/heads/{branch}", "targetRefName": f"refs/heads/{into}",
            "title": title, "description": body})
        try:
            return self._page(made)
        except (KeyError, TypeError, ValueError) as error:
            # Safe to try again: the next try looks for one first.
            raise PreIssuanceFailure(
                f"Azure DevOps gave an answer that makes no sense: {error}") from error

    def _page(self, pull_request: Mapping[str, Any]) -> str:
        return f"{self._project}/_git/{self._repo}/pullrequest/{int(pull_request['pullRequestId'])}"

    def _token(self) -> str:
        program, *rest = self._az
        try:
            done = subprocess.run(
                [shutil.which(program) or program, *rest, "account", "get-access-token",
                 "--resource", _AZURE_DEVOPS, "--query", "accessToken", "--output", "tsv"],
                env=clean_environment(), stdin=subprocess.DEVNULL, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""

    def _ask(self, problem: str, search: Mapping[str, str],
             body: Mapping[str, str] | None = None) -> Any:
        token = self._token()
        if not token:
            raise PreIssuanceFailure(f"{problem}: signed out. Run `{self.sign_in}`")
        url = (f"{self._project}/_apis/git/repositories/{self._repo}/pullrequests?"
               + urlencode({**search, "api-version": "7.1"}))
        status, text = send(url, token, None if body is None else json.dumps(body).encode())
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None  # a sign-in page, most likely
        if status in (200, 201) and isinstance(answer, dict):
            return answer
        why = answer.get("message") if isinstance(answer, dict) else None
        if not why and status in (203, 302, 401):  # it sends you to a page to sign in
            why = f"it did not accept the sign-in. Run `{self.sign_in}` with an account that can use it"
        raise PreIssuanceFailure(f"{problem}: {why or f'it answered {status}'}")


class _StayHere(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the token would go along."""

    def redirect_request(self, *_: Any) -> None:
        return None


def send(url: str, token: str, body: bytes | None) -> tuple[int, str]:
    """One request to Azure DevOps: its status, and what it said."""
    request = urllib.request.Request(url, data=body, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json",
        "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_StayHere).open(request, timeout=100) as answer:
            return answer.status, answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except OSError as error:
        raise PreIssuanceFailure(f"could not reach Azure DevOps: {error}") from error
