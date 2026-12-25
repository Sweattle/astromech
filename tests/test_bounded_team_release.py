"""The Release runbook, through the real command line, with pretend AI answers
and a pretend GitHub. The branch is pushed to a folder on this computer."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from astromech.cli import main
from samples.cli.bounded_team import release
from samples.cli.bounded_team.agent import BadAnswer
from samples.cli.bounded_team.candidate import tree_id
from samples.cli.bounded_team.manager import check_checklist, check_verdict
from samples.cli.bounded_team.record import JUDGES, Attempt, Record, Verdict
from samples.cli.bounded_team.roles import terms
from tests.bounded_team import PretendClaude, commit, git, make_work_copy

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
    print(opened.read_text() if opened.exists() else "[]")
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
        self.gh = (sys.executable, str(self.github / "gh.py"), str(self.github))
        self.printed = ""

        contract = {
            "job": "Make x 2 & tell @someone. Fixes #12", "requirements": [
                {"id": 1, "must": "x is 2", "proof": "Run it"}],
            "commit": git(self.work, "rev-parse", "HEAD"),
            "files": [{"path": FILE, "new": False, "controls_checks": False}],
            "not_in_scope": [], "suggestions": ["Rename x to y"], "questions": [],
            **terms("plan-1", str(self.server), "main", [["python", FILE]])}
        locked = self.state / "plan-1.locked.json"
        locked.write_text(json.dumps(contract), encoding="utf-8")
        self.fingerprint = hashlib.sha256(locked.read_bytes()).hexdigest()

        (self.work / FILE).write_text("x = 2\n", encoding="utf-8")
        tree = tree_id(self.work)
        self.built = Record(self.fingerprint, 0, [
            Attempt("0" * 40, [Verdict("Enforcer", False, "0" * 40, ("x was 5",))]),
            Attempt(tree, [Verdict(judge.value, True, tree) for judge in JUDGES])])
        self.build_file = self.state / "build-1.build.json"
        self.built.save(self.build_file)

        self.parameters = {"work": self.work, "state": self.state, "contract": locked,
                           "fingerprint": self.fingerprint, "build": self.build_file,
                           "tools": Path(sys.executable).parent}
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

    def approve(self) -> int:
        return self._main("approve", "--stage", "open-pr", "--by", "The Owner")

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
    assert waiting.run() == DONE, waiting.printed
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
    assert waiting.run() == DONE  # asking again opens nothing new
    assert git(waiting.server, "rev-parse", "main") != head  # and nothing is merged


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
                 "- Ask @someone", f"python {FILE}"):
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
    log = (waiting.state / "release-1.log").read_text(encoding="utf-8")
    assert "The owner is told (from your words, not the contract's list)" in log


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
    {"title": " "}, {"title": "x" * 71}, {"title": "Fixes #12"}, {"title": "Hi @someone"},
    {"title": "x [skip ci]"}, {"notes": "abc"}, {"notes": None},
])
def test_a_verdict_that_does_not_add_up_is_refused(
    small_repo: Path, change: dict[str, Any],
) -> None:
    assert check_verdict(READY, NUMBERED, small_repo, "HEAD")["verdict"] == "RELEASE"
    with pytest.raises(BadAnswer):
        check_verdict({**READY, **change}, NUMBERED, small_repo, "HEAD")


@pytest.mark.parametrize("items", [
    [], CHECKLIST[1:], [*CHECKLIST, {"what": "x", "requirement": 7}],
    [*CHECKLIST, {"what": " ", "requirement": 1}], CHECKLIST * 16, "abc", None,
])
def test_a_checklist_with_holes_is_refused(items: Any) -> None:
    assert check_checklist({"items": CHECKLIST}, [1]) == NUMBERED
    with pytest.raises(BadAnswer):
        check_checklist({"items": items}, [1])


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
    assert waiting.run() == DONE, waiting.printed


def test_if_github_fails_after_the_push_the_same_run_carries_on(waiting: ReleaseRun) -> None:
    (waiting.github / "down").touch()
    waiting.approve()
    assert waiting.run() == FAILED
    assert "GitHub is down" in waiting.printed
    head = waiting.pushed
    assert head

    (waiting.github / "down").unlink()
    assert waiting.run() == DONE, waiting.printed
    assert waiting.pushed == head


def test_a_pull_request_that_is_already_open_is_not_opened_twice(waiting: ReleaseRun) -> None:
    saved = json.loads((waiting.state / "release-1.release.json").read_bytes())
    git(waiting.work, "push", "-q", "origin", f"{saved['commit']}:refs/heads/{BRANCH}")
    (waiting.github / "opened.json").write_text(json.dumps(
        [{"url": URL, "state": "OPEN", "headRefOid": saved["commit"]}]))
    waiting.approve()
    assert waiting.run() == DONE, waiting.printed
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
    assert waiting.run() == DONE, waiting.printed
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


def test_failing_checks_stop_before_the_release_manager(run: ReleaseRun) -> None:
    (run.work / FILE).write_text("raise SystemExit('it broke')\n", encoding="utf-8")
    tree = tree_id(run.work)
    run.built.attempts[-1] = Attempt(tree, [Verdict(j.value, True, tree) for j in JUDGES])
    run.built.save(run.build_file)
    assert run.run() == FAILED
    assert "it broke" in run.printed
    assert run.claude.prompts == []


def test_a_verdict_on_code_that_has_since_changed_does_not_count(run: ReleaseRun) -> None:
    run.claude.answer({"items": CHECKLIST})
    run.claude.answer(READY, changes={FILE: "x = 666\n"}, forced=True)
    assert run.run() == FAILED
    assert "not what Build accepted: src/cli.py" in run.printed
    saved = json.loads((run.state / "release-1.release.json").read_bytes())
    assert saved["result"] == {}  # not even if the code is put back
