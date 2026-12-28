"""Opens and merges the pull request on Azure DevOps.

It asks Azure DevOps directly, signed in as whoever ran `az login`. The words an
AI wrote go in the request itself, never on a command line, where `az` on
Windows could take part of them for a command.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit

from astromech.operations import PreIssuanceFailure

from .agent import clean_environment
from .hosts import CHANGED, CLOSED, PullRequest, Standing

_MERGE_SECONDS = 60.0  # Azure DevOps merges in the background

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
        self._pulls = f"git/repositories/{repo}/pullrequests"

    def signed_in(self) -> bool:
        return bool(self._token())

    def find(self, branch: str) -> list[PullRequest]:
        found = self._ask("could not ask Azure DevOps for pull requests", self._pulls, {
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
        made = self._ask("Azure DevOps did not open the pull request", self._pulls, {}, {
            "sourceRefName": f"refs/heads/{branch}", "targetRefName": f"refs/heads/{into}",
            "title": title, "description": body})
        try:
            return self._page(made)
        except (KeyError, TypeError, ValueError) as error:
            # Safe to try again: the next try looks for one first.
            raise PreIssuanceFailure(
                f"Azure DevOps gave an answer that makes no sense: {error}") from error

    def standing(self, url: str, commit: str) -> Standing:
        problem = "could not ask Azure DevOps about the pull request"
        number = url.rsplit("/", 1)[-1]
        found = self._ask(problem, f"{self._pulls}/{number}", {})
        try:
            if found["status"] == "completed":
                return Standing(merged=True)
            if found["status"] != "active":
                return Standing(problem=CLOSED)
            last = (found.get("lastMergeSourceCommit") or {}).get("commitId", "")
            if last not in ("", commit):
                return Standing(problem=CHANGED)
            merging = found.get("mergeStatus")
            if merging == "conflicts":
                return Standing(problem="the pull request clashes with newer changes, so "
                                        "Azure DevOps can't merge it")
            if merging in ("failure", "rejectedByPolicy"):
                return Standing(problem="Azure DevOps can't merge it: look at the pull request")
            rules = self._ask(problem, "policy/evaluations", {
                "artifactId": "vstfs:///CodeReview/CodeReviewId/"
                              f"{found['repository']['project']['id']}/{number}"},
                version="7.1-preview.1")
            return _with_rules(rules["value"] if isinstance(rules, dict) else rules,
                               ready=merging == "succeeded" and bool(last))
        except (KeyError, TypeError, AttributeError) as error:
            raise PreIssuanceFailure(
                f"Azure DevOps gave an answer that makes no sense: {error}") from error

    def others(self, into: str, url: str) -> list[str]:
        found = self._ask("could not ask Azure DevOps for pull requests", self._pulls, {
            "searchCriteria.targetRefName": f"refs/heads/{into}",
            "searchCriteria.status": "active"})
        try:
            return [f"{one['title']} ({self._page(one)})"
                    for one in found["value"] if self._page(one) != url]
        except (KeyError, TypeError, ValueError) as error:
            raise PreIssuanceFailure(
                f"Azure DevOps gave an answer that makes no sense: {error}") from error

    def merge(self, url: str, commit: str) -> None:
        self._ask("Azure DevOps did not merge the pull request",
                  f"{self._pulls}/{url.rsplit('/', 1)[-1]}", {},
                  {"status": "completed", "lastMergeSourceCommit": {"commitId": commit}},
                  method="PATCH")
        end = time.monotonic() + _MERGE_SECONDS
        while not (now := self.standing(url, commit)).merged:
            if (now.problem and not now.waiting) or time.monotonic() > end:
                raise PreIssuanceFailure("Azure DevOps has not merged the pull request: "
                                         f"{now.problem or 'it is taking too long'}")
            time.sleep(2)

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

    def _ask(self, problem: str, what: str, search: Mapping[str, str],
             body: Mapping[str, Any] | None = None, *, method: str | None = None,
             version: str = "7.1") -> Any:
        token = self._token()
        if not token:
            raise PreIssuanceFailure(f"{problem}: signed out. Run `{self.sign_in}`")
        url = (f"{self._project}/_apis/{what}?"
               + urlencode({**search, "api-version": version}))
        status, text = send(url, token, None if body is None else json.dumps(body).encode(),
                            method)
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None  # a sign-in page, most likely
        if status in (200, 201) and isinstance(answer, (dict, list)):
            return answer
        why = answer.get("message") if isinstance(answer, dict) else None
        if not why and status in (203, 302, 401):  # it sends you to a page to sign in
            why = f"it did not accept the sign-in. Run `{self.sign_in}` with an account that can use it"
        raise PreIssuanceFailure(f"{problem}: {why or f'it answered {status}'}")


def _with_rules(rules: Sequence[Mapping[str, Any]], *, ready: bool) -> Standing:
    """What the project's own rules say, such as a build that must pass."""
    failed, going = [], []
    needed = [rule for rule in rules
              if rule["configuration"]["isBlocking"] and rule["configuration"]["isEnabled"]]
    for rule in needed:
        name = rule["configuration"]["type"]["displayName"]
        if rule["status"] in ("rejected", "broken"):
            failed.append(name)
        elif rule["status"] in ("queued", "running"):
            going.append(name)
    if failed:
        return Standing(problem=f"Azure DevOps' checks failed: {', '.join(failed)}")
    if going:
        return Standing(problem=f"Azure DevOps is still waiting for: {', '.join(going)}",
                        waiting=True)
    if not ready:
        return Standing(problem="Azure DevOps is still getting the pull request ready",
                        waiting=True)
    return Standing(checks="Azure DevOps' checks passed." if needed
                    else "This project has no checks on Azure DevOps that must pass.")


class _StayHere(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the token would go along."""

    def redirect_request(self, *_: Any) -> None:
        return None


def send(url: str, token: str, body: bytes | None, method: str | None) -> tuple[int, str]:
    """One request to Azure DevOps: its status, and what it said."""
    request = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json",
        "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_StayHere).open(request, timeout=100) as answer:
            return answer.status, answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except OSError as error:
        raise PreIssuanceFailure(f"could not reach Azure DevOps: {error}") from error
