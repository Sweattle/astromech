"""The Release runbook, through the real command line, with pretend AI answers
and a pretend GitHub. The branch is pushed to a folder on this computer."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astromech.cli import main
from astromech.operations import PreIssuanceFailure
from samples.cli.bounded_team import azuredevops, release, ship
from samples.cli.bounded_team.azuredevops import AzureDevOps, read_address
from samples.cli.bounded_team.agent import BadAnswer
from samples.cli.bounded_team.candidate import begin_work, set_aside, tree_id
from samples.cli.bounded_team.manager import check_checklist, check_verdict, checklist_prompt
from samples.cli.bounded_team.record import JUDGES, Attempt, Record, Verdict
from samples.cli.bounded_team.roles import terms
from tests.bounded_team import PYTHON, PretendClaude, commit, git, make_work_copy

pytestmark = pytest.mark.io

DONE, FAILED, WAITING = 0, 1, 2  # Astromech's exit codes

FILE = "src/cli.py"
BRANCH = "bounded-team/plan-1"
URL = "https://github.example/pull/1"

CHECKLIST = [{"what": "x is 2", "requirement": 1},
             {"what": "The owner is told", "requirement": 0}]
MET = [{"id": number, "met": True, "file": FILE, "line": 1, "why": "It is set here"}
       for number in (1, 2)]
NOT_MET = {"id": 2, "met": False, "file": "", "line": 0, "why": "Nothing tells them"}
READY: dict[str, Any] = {
    "verdict": "RELEASE", "title": "Set x to 2", "items": MET, "problems": [],
    "not_checked": [{"what": "A real server", "matters": False}], "notes": ["Ask @someone"]}

# Keeps what it was asked, and remembers the pull request it "opened".
_PRETEND_GH = f"""
import json, pathlib, subprocess, sys
folder, command = pathlib.Path(sys.argv[1]), sys.argv[2:]
opened = folder / "opened.json"
if command[:2] == ["auth", "status"]:
    sys.exit((folder / "signed-out").exists())
if command[:2] == ["pr", "list"]:
    others = folder / "others.json"
    found = json.loads(opened.read_text()) if opened.exists() else []
    if "--base" in command:
        assert command[command.index("--base") + 1] == "main"
        found += json.loads(others.read_text()) if others.exists() else []
    print(json.dumps([{{"title": "Ours", **one}} for one in found]))
if command[:2] == ["pr", "create"]:
    if (folder / "down").exists():
        sys.exit("GitHub is down")
    (folder / "body").write_bytes(sys.stdin.buffer.read())
    (folder / "command").write_text(json.dumps(command))
    commit = subprocess.run(["git", "ls-remote", "origin", "refs/heads/{BRANCH}"],
                            capture_output=True, text=True).stdout.split()[0]
    opened.write_text(json.dumps(
        [{{"url": "{URL}", "state": "OPEN", "headRefOid": commit}}]))
    print("{URL}")
if command[:2] == ["pr", "view"]:
    [found] = json.loads(opened.read_text())
    checks = folder / "checks.json"
    print(json.dumps({{
        "mergeable": "MERGEABLE", "createdAt": "2026-01-01T00:00:00Z",
        "statusCheckRollup": json.loads(checks.read_text()) if checks.exists() else [],
        **found}}))
if command[:2] == ["pr", "merge"]:
    (folder / "merged").write_text(json.dumps(command))
    [found] = json.loads(opened.read_text())
    opened.write_text(json.dumps([{{**found, "state": "MERGED"}}]))
"""


class ReleaseRun:
    """One run of the Release runbook, after a Build run that was accepted."""

    def __init__(self, folder: Path) -> None:
        self.work = make_work_copy(folder)
        self.server = folder / "original"
        self.state = folder / "state"
        self.state.mkdir()
        self.claude = PretendClaude(folder)
        self.github = folder / "pretend-gh"
        self.github.mkdir()
        (self.github / "gh.py").write_text(_PRETEND_GH, encoding="utf-8")
        self.gh = (*PYTHON, str(self.github / "gh.py"), str(self.github))
        self.printed = ""

        contract = {
            "job": "Make x 2 & tell @someone. Fixes #12", "requirements": [
                {"id": 1, "must": "x is 2", "proof": "Run it"}],
            "commit": git(self.work, "rev-parse", "HEAD"),
            "files": [{"path": FILE, "new": False, "controls_checks": False}],
            "not_in_scope": [], "suggestions": ["Rename x to y"], "questions": [],
            **terms("plan-1", str(self.server), "main")}
        locked = self.state / "plan-1.locked.json"
        locked.write_text(json.dumps(contract), encoding="utf-8")
        self.fingerprint = hashlib.sha256(locked.read_bytes()).hexdigest()

        (self.work / FILE).write_text("x = 2\n", encoding="utf-8")
        tree = tree_id(self.work)
        self.built = Record(self.fingerprint, 0, attempts=[
            Attempt("0" * 40, [Verdict("Enforcer", False, "0" * 40, ("x was 5",))]),
            Attempt(tree, [Verdict(judge.value, True, tree) for judge in JUDGES])])
        self.build_file = self.state / "build-1.build.json"
        self.built.save(self.build_file)

        self.parameters = {"work": self.work, "state": self.state, "contract": locked,
                           "fingerprint": self.fingerprint, "build": self.build_file}
        self._common = ["--store", "sqlite", "--sqlite-path", str(folder / "state.db"),
                        "--runbook", "samples.cli.bounded_team.release:runbook",
                        "--run-id", "release-1"]

    def _main(self, *command: str) -> int:
        out = io.StringIO()
        code = main([command[0], *self._common, *command[1:]], environ={}, stdout=out)
        self.printed = out.getvalue()
        return code

    def run(self) -> int:
        parameters = [part for name, value in self.parameters.items()
                      for part in ("--parameter", f"{name}={value}")]
        return self._main("run", "--resource", "demo", *parameters)

    def approve(self, stage: str = "open-pr") -> int:
        return self._main("approve", "--stage", stage, "--by", "The Owner")

    def shown(self) -> dict[str, Any]:
        """What the owner is asked to approve."""
        self._main("status", "--json")
        shown: dict[str, Any] = json.loads(self.printed)["for_approval"]
        return shown

    def manager(self, answer: dict[str, Any] = READY) -> None:
        self.claude.answer({"items": CHECKLIST})
        self.claude.answer(answer)

    @property
    def text(self) -> Path:
        return self.state / "release-1.pr.md"

    @property
    def pushed(self) -> str:
        return git(self.server, "for-each-ref", "--format=%(objectname)",
                   f"refs/heads/{BRANCH}")


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReleaseRun:
    started = ReleaseRun(tmp_path)
    for stage in release.runbook.definition:
        handler = release.runbook.handler(stage)
        for name, command in (("_claude", started.claude.command), ("_gh", started.gh)):
            if hasattr(handler, name):
                monkeypatch.setattr(handler, name, command)
        if isinstance(handler, ship.MergePullRequest):
            monkeypatch.setattr(handler, "_seen", None)  # what another test saw
    return started


@pytest.fixture
def waiting(run: ReleaseRun) -> ReleaseRun:
    """A run whose pull request is written and waiting for the owner."""
    run.manager()
    assert run.run() == WAITING, run.printed
    return run


def test_nothing_is_public_until_the_owner_approves(waiting: ReleaseRun) -> None:
    assert waiting.run() == WAITING
    assert waiting.pushed == ""
    assert not (waiting.github / "opened.json").exists()

    assert waiting.approve() == DONE
    assert waiting.run() == WAITING, waiting.printed
    # What was pushed is one commit on main, holding exactly the reviewed code.
    head = waiting.pushed
    assert git(waiting.server, "rev-parse", f"{head}^") == git(waiting.work, "rev-parse", "HEAD")
    assert git(waiting.server, "rev-parse", f"{head}^{{tree}}") == (
        waiting.built.attempts[-1].tree)
    command = json.loads((waiting.github / "command").read_text())
    assert command[2:] == ["--head", BRANCH, "--base", "main", "--title", "Set x to 2",
                           "--body-file", "-"]
    # What was sent is what the owner read.
    body = (waiting.github / "body").read_text(encoding="utf-8")
    assert waiting.text.read_text(encoding="utf-8") == f"# Set x to 2\n\n{body}"
    assert waiting.run() == WAITING  # asking again opens nothing new
    assert not (waiting.github / "merged").exists()


@pytest.fixture
def opened(waiting: ReleaseRun) -> ReleaseRun:
    """A run whose pull request is open and waiting to be merged."""
    waiting.approve()
    assert waiting.run() == WAITING, waiting.printed
    return waiting


def _checks(run: ReleaseRun, *checks: dict[str, str]) -> None:
    (run.github / "checks.json").write_text(json.dumps(checks), encoding="utf-8")


PASSED = {"name": "python", "status": "COMPLETED", "conclusion": "SUCCESS"}
GOING = {"name": "python", "status": "IN_PROGRESS", "conclusion": ""}
BROKE = {"name": "python", "status": "COMPLETED", "conclusion": "FAILURE"}


def test_the_owner_has_the_last_word_on_the_merge(opened: ReleaseRun) -> None:
    _checks(opened, PASSED)
    shown = opened.shown()
    assert shown["problem"] is None
    for part in ("into main", "Set x to 2", URL, "GitHub's checks passed."):
        assert part in shown["text"]
    assert not (opened.github / "merged").exists()

    assert opened.approve("merge") == DONE
    assert opened.run() == DONE, opened.printed
    assert json.loads((opened.github / "merged").read_text()) == [
        "pr", "merge", URL, "--merge", "--match-head-commit", opened.pushed]


@pytest.mark.parametrize(("checks", "found", "problem"), [
    ([PASSED, BROKE, GOING], {}, "GitHub's checks failed: python"),
    ([{"context": "old", "state": "ERROR"}], {}, "GitHub's checks failed: old"),
    ([PASSED], {"mergeable": "CONFLICTING"}, "clashes with newer changes"),
    ([PASSED], {"headRefOid": "0" * 40}, "has changed since you read it"),
    ([PASSED], {"state": "CLOSED"}, "was closed without being merged"),
])
def test_a_pull_request_that_is_not_ready_is_not_merged(
    opened: ReleaseRun, checks: list[dict[str, str]], found: dict[str, str], problem: str,
) -> None:
    file = opened.github / "opened.json"
    file.write_text(json.dumps([{**json.loads(file.read_text())[0], **found}]))
    _checks(opened, *checks)
    shown = opened.shown()
    assert shown["text"] is None and problem in shown["problem"]
    opened.approve("merge")  # from the command line, without looking
    assert opened.run() == FAILED
    assert problem in opened.printed and "Nothing was merged" in opened.printed
    assert not (opened.github / "merged").exists()


@pytest.mark.parametrize(("checks", "found", "waits_for"), [
    ([GOING], {}, "GitHub's checks are still running: python"),
    ([{"context": "old", "state": "PENDING"}], {}, "GitHub's checks are still running: old"),
    ([PASSED], {"mergeable": "UNKNOWN"}, "still getting the pull request ready"),
    ([], {"createdAt": "2999-01-01T00:00:00Z"}, "still getting the pull request ready"),
])
def test_an_early_yes_waits_for_the_checks(
    opened: ReleaseRun, monkeypatch: pytest.MonkeyPatch, checks: list[dict[str, str]],
    found: dict[str, str], waits_for: str,
) -> None:
    file = opened.github / "opened.json"
    as_opened = file.read_text()
    file.write_text(json.dumps([{**json.loads(as_opened)[0], **found}]))
    _checks(opened, *checks)
    shown = opened.shown()
    assert shown["problem"] is None
    assert "it will only be merged if they pass" in shown["text"]
    assert opened.approve("merge") == DONE

    def finish(_: float) -> None:
        assert not (opened.github / "merged").exists()
        file.write_text(as_opened)
        _checks(opened, PASSED)

    monkeypatch.setattr(
        ship, "time", SimpleNamespace(monotonic=time.monotonic, sleep=finish))
    assert opened.run() == DONE, opened.printed
    assert (opened.github / "merged").exists()
    logs = "".join(log.read_text(encoding="utf-8-sig") for log in opened.state.glob("*.log"))
    assert waits_for in logs


def test_the_owner_is_warned_of_another_pull_request(opened: ReleaseRun) -> None:
    _checks(opened, PASSED)
    assert "WARNING" not in opened.shown()["text"]  # its own doesn't count
    (opened.github / "others.json").write_text(json.dumps(
        [{"title": "Fix the lamp", "url": "https://github.example/pull/2"}]))
    ship_stage = release.runbook.handler(release.runbook.definition.stage("merge"))
    assert isinstance(ship_stage, ship.MergePullRequest)
    ship_stage._seen = None
    text = opened.shown()["text"]
    assert "- Fix the lamp (https://github.example/pull/2)" in text and "Ours" not in text


def test_a_merge_the_owner_made_themselves_is_enough(opened: ReleaseRun) -> None:
    file = opened.github / "opened.json"
    file.write_text(json.dumps([{**json.loads(file.read_text())[0], "state": "MERGED"}]))
    opened.approve("merge")
    assert opened.run() == DONE, opened.printed
    assert not (opened.github / "merged").exists()


def test_accepted_code_can_be_released_after_the_copy_was_cleared(run: ReleaseRun) -> None:
    begin_work(run.work, git(run.work, "rev-parse", "HEAD"))
    assert set_aside(run.work)
    commit(run.server, "something new")
    git(run.work, "pull", "-q")  # as a new Plan would
    run.manager()
    assert run.run() == WAITING, run.printed
    assert tree_id(run.work) == run.built.attempts[-1].tree
    # Even cleared again, what was approved is what goes out.
    assert set_aside(run.work)
    run.approve()
    assert run.run() == WAITING, run.printed
    assert git(run.server, "rev-parse", f"{run.pushed}^{{tree}}") == run.built.attempts[-1].tree


def test_the_owner_is_shown_exactly_what_would_be_public(waiting: ReleaseRun) -> None:
    waiting._main("status", "--json")
    written = waiting.text.read_bytes()
    assert json.loads(waiting.printed)["for_approval"] == {
        "text": written.decode("utf-8"), "problem": None}
    waiting.text.write_bytes(written + b"more")
    waiting._main("status", "--json")
    shown = json.loads(waiting.printed)["for_approval"]
    assert shown["text"] is None and "has changed since" in shown["problem"]


def test_the_pull_request_keeps_ai_words_in_code_blocks(waiting: ReleaseRun) -> None:
    outside, inside = "", False
    for line in waiting.text.read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            inside = not inside
        elif not inside:
            outside += line + "\n"
    assert "@" not in outside and "#12" not in outside
    whole = waiting.text.read_text(encoding="utf-8")
    for part in ("tell @someone. Fixes #12", "- The owner is told", "- A real server",
                 "- Ask @someone", "its tests have not been run"):
        assert part in whole


def test_the_checklist_is_written_before_any_verdict_is_seen(waiting: ReleaseRun) -> None:
    first, second = waiting.claude.prompts
    assert "Make x 2 & tell @someone" in first
    for part in ("x was 5", "PASS", "+x = 2"):
        assert part not in first
        assert part in second
    assert "The owner is told" in second
    for prompt in (first, second):
        assert "Rename x to y" not in prompt


@pytest.mark.parametrize(("change", "reason"), [
    ({"items": [MET[0], NOT_MET]}, "Not met: The owner is told (Nothing tells them)"),
    ({"problems": ["The guide is wrong"]}, "The guide is wrong"),
    ({"not_checked": [{"what": "Azure", "matters": True}]}, "Could not be checked: Azure"),
])
def test_hold_ends_the_run_and_nothing_is_sent(
    run: ReleaseRun, change: dict[str, Any], reason: str,
) -> None:
    run.manager({**READY, "verdict": "HOLD", **change})
    assert run.run() == FAILED
    assert reason in run.printed
    assert run.run() == FAILED
    assert len(run.claude.prompts) == 2
    assert not run.text.exists() and run.pushed == ""


@pytest.fixture(scope="module")
def small_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_work_copy(tmp_path_factory.mktemp("small"))


NUMBERED = [{"id": number, **item} for number, item in enumerate(CHECKLIST, start=1)]


@pytest.mark.parametrize("change", [
    {"items": [MET[0], NOT_MET]}, {"problems": ["Broken"]},
    {"not_checked": [{"what": "Azure", "matters": True}]},
    {"verdict": "HOLD"}, {"verdict": "PASS"}, {"items": MET[:1]}, {"items": []},
    {"items": [MET[0], {**MET[1], "line": 99}]}, {"items": [MET[0], {**MET[1], "file": "no.py"}]},
    {"items": [MET[0], {**MET[1], "met": "yes"}]},
    {"not_checked": [{"what": "Azure", "matters": "no"}]},
    {"title": " "}, {"title": "#"}, {"title": None}, {"notes": "abc"}, {"notes": None},
])
def test_a_verdict_that_does_not_add_up_is_refused(
    small_repo: Path, change: dict[str, Any],
) -> None:
    assert check_verdict(READY, NUMBERED, small_repo, "HEAD")["verdict"] == "RELEASE"
    with pytest.raises(BadAnswer):
        check_verdict({**READY, **change}, NUMBERED, small_repo, "HEAD")


@pytest.mark.parametrize(("title", "fitted"), [
    ("Fixes #12 for @someone [skip ci]", "Fixes 12 for someone skip ci"),
    ("word " * 14, "word " * 13 + "word"), ("word " * 15, "word " * 13 + "word"),
    ("a" * 68 + ", and more", "a" * 68), ("x" * 71, "x" * 70),
])
def test_a_poor_title_is_put_right_and_not_asked_for_again(
    small_repo: Path, title: str, fitted: str,
) -> None:
    assert check_verdict({**READY, "title": title}, NUMBERED, small_repo, "HEAD")[
        "title"] == fitted


@pytest.mark.parametrize("items", [
    [], CHECKLIST[1:], [*CHECKLIST, {"what": "x", "requirement": 7}],
    [*CHECKLIST, {"what": " ", "requirement": 1}], CHECKLIST * 16, "abc", None,
])
def test_a_checklist_with_holes_is_refused(items: Any) -> None:
    assert check_checklist({"items": CHECKLIST}, [1]) == NUMBERED
    with pytest.raises(BadAnswer):
        check_checklist({"items": items}, [1])


def test_a_big_job_has_room_for_a_long_checklist() -> None:
    wanted = list(range(1, 37))
    items = [{"what": "x", "requirement": number} for number in wanted * 2]
    assert len(check_checklist({"items": items}, wanted)) == 72
    with pytest.raises(BadAnswer, match="more than 72"):
        check_checklist({"items": [*items, items[0]]}, wanted)
    assert "At most 72 items" in checklist_prompt("the contract", len(wanted))
    assert "At most 30 items" in checklist_prompt("the contract", 1)


def test_builds_retries_count_here_too(run: ReleaseRun) -> None:
    run.built.retries_used = 2
    run.built.save(run.build_file)
    run.claude.answer(None)
    run.manager()  # must never be reached
    assert run.run() == FAILED
    assert "There are no retries left" in run.printed
    assert len(run.claude.prompts) == 1


def test_an_edited_pull_request_is_not_sent(waiting: ReleaseRun) -> None:
    original = waiting.text.read_bytes()
    waiting.text.write_bytes(original.replace(b"x is 2", b"x is 3"))
    waiting.approve()
    assert waiting.run() == FAILED
    assert "has changed since it was written" in waiting.printed
    assert waiting.pushed == ""

    waiting.text.write_bytes(original)  # put it back, and the same run carries on
    assert waiting.run() == WAITING, waiting.printed


def test_if_github_fails_after_the_push_the_same_run_carries_on(waiting: ReleaseRun) -> None:
    (waiting.github / "down").touch()
    waiting.approve()
    assert waiting.run() == FAILED
    assert "GitHub is down" in waiting.printed
    head = waiting.pushed
    assert head

    (waiting.github / "down").unlink()
    assert waiting.run() == WAITING, waiting.printed
    assert waiting.pushed == head


def test_a_pull_request_that_is_already_open_is_not_opened_twice(waiting: ReleaseRun) -> None:
    saved = json.loads((waiting.state / "release-1.release.json").read_bytes())
    git(waiting.work, "push", "-q", "origin", f"{saved['commit']}:refs/heads/{BRANCH}")
    (waiting.github / "opened.json").write_text(json.dumps(
        [{"url": URL, "state": "OPEN", "headRefOid": saved["commit"]}]))
    waiting.approve()
    assert waiting.run() == WAITING, waiting.printed
    assert not (waiting.github / "command").exists()


@pytest.mark.parametrize("how", ["branch", "closed pull request"])
def test_a_branch_used_for_something_else_is_left_alone(waiting: ReleaseRun, how: str) -> None:
    before = ""
    if how == "branch":
        before = git(waiting.server, "rev-parse", "main")
        git(waiting.server, "branch", BRANCH, "main")
    else:
        saved = json.loads((waiting.state / "release-1.release.json").read_bytes())
        (waiting.github / "opened.json").write_text(json.dumps(
            [{"url": URL, "state": "CLOSED", "headRefOid": saved["commit"]}]))
    waiting.approve()
    assert waiting.run() == FAILED
    assert "already been used for something else" in waiting.printed
    assert waiting.pushed == before


class PretendAzureDevOps:
    """Answers as Azure DevOps does, and remembers what it was sent."""

    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []
        self.asked: list[tuple[str, str]] = []
        self.answer: tuple[int, str] | None = None  # say this, whatever is asked
        self.rules: list[dict[str, Any]] = []

    def send(
        self, url: str, token: str, body: bytes | None, method: str | None,
    ) -> tuple[int, str]:
        self.asked.append((url, token))
        if self.answer:
            return self.answer
        if "/policy/evaluations?" in url:
            return 200, json.dumps({"value": self.rules})
        if "/pullrequests/7?" in url:
            if body is not None:
                assert method == "PATCH"
                self.opened[0] |= json.loads(body)
            return 200, json.dumps(self.opened[0])
        if body is None:
            return 200, json.dumps({"value": self.opened})
        self.opened.append({**json.loads(body), "pullRequestId": 7, "status": "active",
                            "mergeStatus": "succeeded",
                            "repository": {"project": {"id": "a-project"}}})
        return 201, json.dumps(self.opened[-1])


ADDRESS = ("my org", "app", "tool")
PAGE = "https://dev.azure.com/my%20org/app/_git/tool/pullrequest/7"


@pytest.fixture
def azure(monkeypatch: pytest.MonkeyPatch) -> PretendAzureDevOps:
    """The project is on Azure DevOps, and `az` is signed in."""
    pretend = PretendAzureDevOps()
    az = (sys.executable, "-c", "print('a-token')")
    monkeypatch.setattr(azuredevops, "send", pretend.send)
    monkeypatch.setattr(ship, "host_for", lambda *_: AzureDevOps(az, ADDRESS))
    return pretend


def test_a_pull_request_on_azure_devops(azure: PretendAzureDevOps, run: ReleaseRun) -> None:
    run.manager()
    assert run.run() == WAITING, run.printed
    assert azure.opened == []
    run.approve()
    assert run.run() == WAITING, run.printed
    [opened] = azure.opened
    assert (opened["sourceRefName"], opened["targetRefName"], opened["title"]) == (
        f"refs/heads/{BRANCH}", "refs/heads/main", "Set x to 2")
    # What was sent is what the owner read.
    assert run.text.read_text(encoding="utf-8") == f"# Set x to 2\n\n{opened['description']}"
    assert PAGE in (run.state / "release-1.log").read_text(encoding="utf-8")
    assert run.pushed
    for url, token in azure.asked:
        assert url.startswith("https://dev.azure.com/my%20org/app/_apis/")
        assert token == "a-token"


def _rule(status: str, *, blocking: bool = True) -> dict[str, Any]:
    return {"status": status, "configuration": {
        "isBlocking": blocking, "isEnabled": True, "type": {"displayName": "Build"}}}


@pytest.mark.parametrize(("rules", "problem"), [
    ([], ""), ([_rule("approved"), _rule("rejected", blocking=False)], ""),
    ([_rule("rejected")], "Azure DevOps' checks failed: Build"),
])
def test_merging_on_azure_devops(
    azure: PretendAzureDevOps, run: ReleaseRun, rules: list[dict[str, Any]], problem: str,
) -> None:
    run.manager()
    run.run()
    run.approve()
    assert run.run() == WAITING, run.printed
    azure.opened[0]["lastMergeSourceCommit"] = {"commitId": run.pushed}
    azure.rules = rules
    assert problem in (run.shown()["problem"] or "")
    run.approve("merge")
    assert run.run() == (FAILED if problem else DONE), run.printed
    assert problem in run.printed
    assert azure.opened[0]["status"] == ("active" if problem else "completed")


def test_an_early_yes_waits_for_azure_devops_too(
    azure: PretendAzureDevOps, run: ReleaseRun, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run.manager()
    run.run()
    run.approve()
    assert run.run() == WAITING, run.printed
    azure.opened[0]["lastMergeSourceCommit"] = {"commitId": run.pushed}
    azure.rules = [_rule("running")]
    azure.opened.append({"pullRequestId": 8, "status": "active", "title": "Fix the lamp"})
    text = run.shown()["text"]
    assert "Azure DevOps hasn't finished its checks" in text
    assert f"- Fix the lamp ({PAGE[:-1]}8)" in text and "Set x to 2 (" not in text
    run.approve("merge")

    def finish(_: float) -> None:
        assert azure.opened[0]["status"] == "active"
        azure.rules = [_rule("approved")]

    monkeypatch.setattr(
        ship, "time", SimpleNamespace(monotonic=time.monotonic, sleep=finish))
    assert run.run() == DONE, run.printed
    assert azure.opened[0]["status"] == "completed"


def test_azure_devops_is_not_asked_for_a_second_one(
    azure: PretendAzureDevOps, run: ReleaseRun,
) -> None:
    run.manager()
    run.run()
    azure.opened.append({"pullRequestId": 7, "status": "active"})  # it hasn't said the commit yet
    run.approve()
    assert run.run() == WAITING, run.printed
    assert len(azure.opened) == 1


@pytest.mark.parametrize(("status", "text", "problem"), [
    (203, "<html>Sign in</html>", "did not accept the sign-in"),
    (302, "", "did not accept the sign-in"),
    (500, "", "it answered 500"),
    (404, '{"message": "TF200016: The project does not exist."}', "TF200016"),
])
def test_azure_devops_saying_no_stops_the_run_before_any_ai(
    azure: PretendAzureDevOps, run: ReleaseRun, status: int, text: str, problem: str,
) -> None:
    azure.answer = (status, text)
    assert run.run() == FAILED
    assert problem in run.printed
    assert run.claude.prompts == []


@pytest.mark.parametrize("az", [
    (sys.executable, "-c", "raise SystemExit('Please run az login')"),
    ("no-such-command-here",),
])
def test_azure_devops_signed_out(
    run: ReleaseRun, monkeypatch: pytest.MonkeyPatch, az: tuple[str, ...],
) -> None:
    monkeypatch.setattr(ship, "host_for", lambda *_: AzureDevOps(az, ADDRESS))
    assert run.run() == FAILED
    assert "Azure DevOps is signed out: run `az login`" in run.printed


@pytest.mark.parametrize(("repo", "address"), [
    ("https://dev.azure.com/org/my%20app/_git/tool", ("org", "my app", "tool")),
    ("https://org@dev.azure.com/org/app/_git/tool/", ("org", "app", "tool")),
    ("https://dev.azure.com/org/_git/tool", ("org", "tool", "tool")),
    ("https://org.visualstudio.com/DefaultCollection/app/_git/tool", ("org", "app", "tool")),
    ("git@ssh.dev.azure.com:v3/org/app/tool", ("org", "app", "tool")),
    ("https://github.com/me/tool", None),
    ("https://dev.azure.com.example.com/org/app/_git/tool", None),
    ("C:\\somewhere\\tool", None),
])
def test_which_addresses_are_azure_devops(
    repo: str, address: tuple[str, str, str] | None,
) -> None:
    assert read_address(repo) == address


def test_an_azure_devops_address_with_no_repo_is_refused() -> None:
    with pytest.raises(PreIssuanceFailure, match="It looks like"):
        read_address("https://dev.azure.com/org/app")


def test_a_long_description_is_cut_before_the_owner_reads_it() -> None:
    text = "# Title\n\n## What\n\n````text\n" + "a \U0001f600 line\n" * 900 + "````\nThe end"
    short = ship._fit(text, 4000)
    body = short.removeprefix("# Title\n\n")
    assert 3900 < len(body.encode("utf-16-le")) // 2 <= 4000
    assert body.count("````") == 2 and "only 4000 characters fit" in body
    assert ship._fit(text, None) == text


def test_nothing_is_sent_to_another_repo(waiting: ReleaseRun, tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "--bare", "elsewhere")
    git(waiting.work, "remote", "set-url", "origin", str(tmp_path / "elsewhere"))
    waiting.approve()
    assert waiting.run() == FAILED
    assert "check the work and repo parameters" in waiting.printed
    assert git(tmp_path / "elsewhere", "for-each-ref") == ""


def test_main_moving_on_is_only_a_warning(waiting: ReleaseRun) -> None:
    commit(waiting.server, "something new")
    waiting.approve()
    assert waiting.run() == WAITING, waiting.printed
    assert "main has moved since" in (
        waiting.state / "release-1.log").read_text(encoding="utf-8")


@pytest.mark.parametrize(("spoil", "problem"), [
    ("code", "not what Build accepted: src/cli.py"),
    ("rejected", "has not ended with accepted code"),
    ("other contract", "for a different contract"),
    ("no build", "there is no Build record"),
    ("signed out", "GitHub is signed out"),
])
def test_start_refuses(run: ReleaseRun, spoil: str, problem: str) -> None:
    if spoil == "code":
        (run.work / FILE).write_text("x = 666\n", encoding="utf-8")
    elif spoil == "rejected":
        run.built.attempts.pop()
        run.built.save(run.build_file)
    elif spoil == "other contract":
        run.built.contract = "0" * 64
        run.built.save(run.build_file)
    elif spoil == "no build":
        run.build_file.unlink()
    else:
        (run.github / "signed-out").touch()
    assert run.run() == FAILED
    assert problem in run.printed
    assert run.claude.prompts == []
    assert not (run.state / "release-1.release.json").exists()


def test_a_verdict_on_code_that_has_since_changed_does_not_count(run: ReleaseRun) -> None:
    run.claude.answer({"items": CHECKLIST})
    run.claude.answer(READY, changes={FILE: "x = 666\n"}, forced=True)
    assert run.run() == FAILED
    assert "not what Build accepted: src/cli.py" in run.printed
    saved = json.loads((run.state / "release-1.release.json").read_bytes())
    assert saved["result"] == {}  # not even if the code is put back
