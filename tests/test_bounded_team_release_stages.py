"""What each stage of the Release runbook decides, with a pretend Git, code host and agent.

test_bounded_team_release.py runs the same stages for real, through the command line.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astromech.leasekeeper import LeaseLostError
from astromech.models import Stage
from astromech.operations import PreIssuanceFailure, ProviderTerminalFailure
from astromech.runner import StageContext, StageOutput
from samples.cli.bounded_team import job, release, ship, verdict
from samples.cli.bounded_team.agent import CLAUDE_CODE, CODEX
from samples.cli.bounded_team.azuredevops import AzureDevOps
from samples.cli.bounded_team.github import GitHub
from samples.cli.bounded_team.hosts import CHANGED, CLOSED, PullRequest, Standing
from samples.cli.bounded_team.record import (
    JUDGES, Attempt, Record, ReleaseRecord, Verdict, load_release,
)
from samples.cli.bounded_team.roles import RETRIES, SPLICE, terms

# A failure of the first kind can be put right and the same run carries on. After one of
# the second kind, the run is over.
FOR_NOW, FOR_GOOD = PreIssuanceFailure, ProviderTerminalFailure

FILE = "src/cli.py"
BRANCH = "bounded-team/plan-1"
BASE, NEWER = "base-commit", "newer-commit"
OLD_CODE, ACCEPTED, OTHER_CODE = "old-code", "accepted-code", "other-code"

LISTED = {"items": [{"what": "x is 2", "requirement": 1}]}
CHECKLIST = [{"id": 1, "what": "x is 2", "requirement": 1}]
READY: dict[str, Any] = {
    "verdict": "RELEASE", "title": "Set x to 2", "problems": [], "not_checked": [],
    "items": [{"id": 1, "met": True, "file": FILE, "line": 1, "why": "It is set here"}],
    "notes": ["Ask @someone about #7"]}
HOLD: dict[str, Any] = {**READY, "verdict": "HOLD", "problems": ["The guide is wrong"]}


class PretendGit:
    """The work copy and the server. A fingerprint is just a word here."""

    def __init__(self) -> None:
        self.code, self.head = ACCEPTED, BASE
        self.ignored: list[str] = []
        self.trees = {BASE: OLD_CODE, NEWER: OLD_CODE}
        self.server = {"main": BASE}
        self.wrong_repo: list[str] = []

    def tree_id(self, work: Path) -> str:
        return self.code

    def tree_of(self, work: Path, commit: str) -> str:
        return self.trees[commit]

    def head_commit(self, work: Path) -> str:
        return self.head

    def changed_files(self, work: Path, old: str, new: str) -> list[str]:
        return [] if old == new else [FILE]

    def ignored_files(self, work: Path) -> list[str]:
        return self.ignored

    def difference(self, work: Path, old: str, new: str) -> str:
        return f"from {old} to {new}"

    def bring_back(self, work: Path, commit: str, tree: str, now: str) -> bool:
        if (self.head, now) == (commit, tree) or now != self.trees[self.head]:
            return False
        self.head, self.code = commit, tree
        return True

    def make_commit(self, work: Path, tree: str, parent: str, message: str) -> str:
        commit = f"{message}: {tree} on {parent}"
        self.trees[commit] = tree
        return commit

    def on_server(self, work: Path, branch: str) -> str:
        return self.server.get(branch, "")

    def push(self, work: Path, commit: str, branch: str) -> None:
        if self.server.setdefault(branch, commit) != commit:
            raise PreIssuanceFailure("git push failed: rejected")

    def repo_problems(self, work: Path, repo: str) -> list[str]:
        return self.wrong_repo


class PretendHost:
    """The pull requests on the server, and what they say."""

    name = "PretendHub"
    sign_in = "hub login"

    def __init__(self) -> None:
        self.longest: int | None = None
        self.signed = True
        self.down = ""  # why it can't open, find or look at a pull request
        self.pulls: list[PullRequest] = []
        self.said: list[dict[str, str]] = []  # what each pull request made here says
        self.now = Standing(checks="All checks passed.")
        self.open: list[str] | str = []  # the others, or why it can't say
        self.merged: list[tuple[str, str]] = []

    def signed_in(self) -> bool:
        return self.signed

    def find(self, branch: str) -> list[PullRequest]:
        self._answer()
        return self.pulls

    def create(self, *, branch: str, into: str, title: str, body: str) -> str:
        self._answer()
        self.said.append({"branch": branch, "into": into, "title": title, "body": body})
        self.pulls.append(PullRequest(f"https://hub.example/{len(self.said)}", True, ""))
        return self.pulls[-1].url

    def standing(self, url: str, commit: str) -> Standing:
        self._answer()
        return self.now

    def others(self, into: str, url: str) -> list[str]:
        if isinstance(self.open, str):
            raise PreIssuanceFailure(self.open)
        return self.open

    def merge(self, url: str, commit: str) -> None:
        self.merged.append((url, commit))

    def _answer(self) -> None:
        if self.down:
            raise PreIssuanceFailure(self.down)


class Desk:
    """One Release run: its files, and the pretend world around it."""

    def __init__(self, folder: Path) -> None:
        self.git, self.host = PretendGit(), PretendHost()
        self.answers: list[dict[str, Any]] = []
        self.prompts: list[str] = []
        self.agent_leaves = ""  # the code there is after an agent has worked
        self.ai_problems: list[str] = []
        self.asked_about = ""  # the AI that was looked at
        self.outputs: list[StageOutput] = []
        self.ours = True  # whether this worker still holds the lease

        self.work, self.state = folder / "work", folder / "state"
        self.work.mkdir()
        self.state.mkdir()
        self.lock(CLAUDE_CODE)

    def lock(self, models: str, crew: str = "") -> None:
        locked = self.state / "plan-1.locked.json"
        locked.write_text(json.dumps({
            "job": "Make x 2 & tell @someone. Fixes #12", "commit": BASE,
            "requirements": [{"id": 1, "must": "x is 2", "proof": "Run it"}],
            "files": [{"path": FILE, "new": False, "controls_checks": False}],
            "not_in_scope": [], "suggestions": [], "questions": [],
            **terms("plan-1", "https://hub.example/me/tool", "main", models, crew)}),
            encoding="utf-8")
        self.fingerprint = hashlib.sha256(locked.read_bytes()).hexdigest()
        self.build_file = self.state / "build-1.build.json"
        self.built = Record(self.fingerprint, attempts=[
            Attempt(OTHER_CODE, [Verdict("Enforcer", False, OTHER_CODE, ("x was 5",))]),
            Attempt(ACCEPTED, [Verdict(judge.value, True, ACCEPTED) for judge in JUDGES])])
        self.built.save(self.build_file)
        self.parameters = {
            "work": str(self.work), "state": str(self.state), "contract": str(locked),
            "fingerprint": self.fingerprint, "build": str(self.build_file)}

    @property
    def context(self) -> StageContext:
        return StageContext(
            runbook_id="bounded-team-release", run_id="release-1", resource_id="demo",
            stage=Stage("any"), parameters=self.parameters, fencing_token=1,
            _guard=self._guard, _record=self.outputs.append)

    def _guard(self) -> None:
        if not self.ours:
            raise LeaseLostError("another worker has this run")

    def ask(self, role: object, prompt: str, *_: object, **__: object) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.git.code = self.agent_leaves or self.git.code
        return self.answers.pop(0)

    def look_at(self, ai: str, claude: object) -> list[str]:
        self.asked_about = ai
        return self.ai_problems

    @property
    def record_file(self) -> Path:
        return self.state / "release-1.release.json"

    @property
    def record(self) -> ReleaseRecord:
        return load_release(self.record_file)

    def has_got_to(self, **done: Any) -> None:
        """Write the record that the stages before this one would have left."""
        ReleaseRecord(self.fingerprint, tree=ACCEPTED, **done).save(self.record_file)

    @property
    def text_file(self) -> Path:
        return self.state / "release-1.pr.md"

    @property
    def text(self) -> str:
        return self.text_file.read_bytes().decode("utf-8")

    @property
    def log(self) -> str:
        return (self.state / "release-1.log").read_text(encoding="utf-8")


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    made = Desk(tmp_path)
    for name in ("tree_id", "bring_back", "changed_files", "ignored_files"):
        monkeypatch.setattr(job, name, getattr(made.git, name))
    for name in ("tree_of", "difference", "make_commit", "push", "head_commit", "on_server",
                 "repo_problems"):
        monkeypatch.setattr(ship, name, getattr(made.git, name))
    monkeypatch.setattr(job, "ask", made.ask)
    monkeypatch.setattr(ship, "ai_problems", made.look_at)
    monkeypatch.setattr(ship, "host_for", lambda *_: made.host)
    monkeypatch.setattr(verdict, "line_count", lambda *_: 1)
    return made


@pytest.fixture
def written(desk: Desk) -> Desk:
    """A run whose pull request is written, for the owner to read."""
    desk.has_got_to(checklist=CHECKLIST, result=READY)
    ship.Prepare().act(desk.context)
    return desk


@pytest.fixture
def opened(written: Desk) -> Desk:
    """A run whose pull request is open."""
    ship.OpenPullRequest().act(written.context)
    return written


# Every stage: the right Build, the right contract, the right code


def test_a_release_takes_the_code_and_the_retries_from_build(desk: Desk) -> None:
    desk.built.retries_used = 1
    desk.built.save(desk.build_file)
    record = ship.Release(desk.context).record
    assert (record.tree, record.retries_used) == (ACCEPTED, 1)


def test_a_missing_build_record_is_refused(desk: Desk) -> None:
    desk.build_file.unlink()
    with pytest.raises(FOR_NOW, match="there is no Build record"):
        ship.Release(desk.context)


def test_a_build_that_ended_without_accepted_code_is_refused(desk: Desk) -> None:
    desk.built.attempts.pop()
    desk.built.save(desk.build_file)
    with pytest.raises(FOR_NOW, match="has not ended with accepted code"):
        ship.Release(desk.context)


def test_a_build_for_another_contract_is_refused(desk: Desk) -> None:
    desk.built.contract = "0" * 64
    desk.built.save(desk.build_file)
    with pytest.raises(FOR_NOW, match="for a different contract"):
        ship.Release(desk.context)


def test_a_run_that_began_with_another_contract_is_over(desk: Desk) -> None:
    ReleaseRecord("0" * 64, tree=ACCEPTED).save(desk.record_file)
    with pytest.raises(FOR_GOOD, match="began with a different contract"):
        ship.Release(desk.context)


def test_exactly_the_accepted_code_may_go_on(desk: Desk) -> None:
    ship.Release(desk.context).begin()


@pytest.mark.parametrize(("spoil", "problem"), [
    ({"code": OTHER_CODE}, FILE),
    ({"ignored": ["secrets.env"]}, "secrets.env"),
    ({"head": NEWER}, "it is at another commit"),
])
def test_anything_but_the_accepted_code_is_refused(
    desk: Desk, spoil: dict[str, Any], problem: str,
) -> None:
    vars(desk.git).update(spoil)
    with pytest.raises(FOR_NOW, match=f"not what Build accepted: {problem}"):
        ship.Release(desk.context).begin()
    assert desk.git.code == spoil.get("code", ACCEPTED)  # someone's work is left alone


def test_the_accepted_code_comes_back_if_a_newer_job_cleared_the_copy(desk: Desk) -> None:
    desk.git.code, desk.git.head = OLD_CODE, NEWER
    ship.Release(desk.context).begin()
    assert (desk.git.code, desk.git.head) == (ACCEPTED, BASE)
    assert "Put this job's code back" in desk.log


# Start


def test_start_writes_the_record_when_everything_is_ready(desk: Desk) -> None:
    ship.Start().act(desk.context)
    assert desk.record.tree == ACCEPTED


def test_start_lists_every_problem_at_once_and_begins_nothing(desk: Desk) -> None:
    desk.git.wrong_repo = ["it is a copy of another project"]
    desk.ai_problems = ["Claude is signed out"]
    desk.host.signed = False
    with pytest.raises(FOR_NOW) as stopped:
        ship.Start().act(desk.context)
    for problem in ("it is a copy of another project", "Claude is signed out",
                    "PretendHub is signed out: run `hub login`"):
        assert problem in str(stopped.value)
    assert not desk.record_file.exists()


@pytest.mark.parametrize("models,crew,ai", [
    (CLAUDE_CODE, "", CLAUDE_CODE),
    (SPLICE, "coder=Grok/grok-4.7, release-manager=Codex/gpt-6.2-sol", CODEX)])
def test_start_looks_at_the_ai_that_the_release_manager_has(
    desk: Desk, models: str, crew: str, ai: str,
) -> None:
    desk.lock(models, crew)
    ship.Start().act(desk.context)
    assert desk.asked_about == ai


def test_start_finds_out_early_that_the_host_does_not_answer(desk: Desk) -> None:
    desk.host.down = "no such repo"
    with pytest.raises(FOR_NOW, match="no such repo"):
        ship.Start().act(desk.context)


@pytest.mark.parametrize("name", ["contract", "build"])
def test_start_refuses_files_the_agents_could_change(desk: Desk, name: str) -> None:
    inside = desk.work / "copy.json"
    inside.write_bytes(Path(desk.parameters[name]).read_bytes())
    desk.parameters[name] = str(inside)
    with pytest.raises(FOR_NOW, match=f"the {name} parameter is inside the work copy"):
        ship.Start().act(desk.context)


def test_start_refuses_code_that_build_did_not_accept(desk: Desk) -> None:
    desk.git.code = OTHER_CODE
    with pytest.raises(FOR_NOW, match="not what Build accepted"):
        ship.Start().act(desk.context)
    assert not desk.record_file.exists()


# Checklist


def test_the_checklist_is_kept_and_made_without_seeing_any_verdict(desk: Desk) -> None:
    desk.answers = [LISTED]
    ship.Checklist().act(desk.context)
    assert desk.record.checklist == CHECKLIST
    assert "Make x 2 & tell @someone" in desk.prompts[0]
    assert "x was 5" not in desk.prompts[0]


def test_a_checklist_that_is_written_down_is_not_asked_for_again(desk: Desk) -> None:
    desk.has_got_to(checklist=CHECKLIST)
    ship.Checklist().act(desk.context)
    assert desk.prompts == [] and desk.record.checklist == CHECKLIST


def test_a_checklist_from_an_agent_that_changed_the_code_does_not_count(desk: Desk) -> None:
    desk.has_got_to()
    desk.answers, desk.agent_leaves = [LISTED], OTHER_CODE
    with pytest.raises(FOR_NOW, match="not what Build accepted"):
        ship.Checklist().act(desk.context)
    assert desk.record.checklist == []


def test_the_retries_build_used_are_gone_here_too(desk: Desk) -> None:
    desk.built.retries_used = RETRIES
    desk.built.save(desk.build_file)
    desk.answers = [{"items": []}, LISTED]
    with pytest.raises(FOR_GOOD, match="no retries left"):
        ship.Checklist().act(desk.context)
    assert len(desk.prompts) == 1


# Verdict


def test_a_release_verdict_lets_the_run_go_on(desk: Desk) -> None:
    desk.has_got_to(checklist=CHECKLIST)
    desk.answers = [READY]
    ship.Judge().act(desk.context)
    assert desk.record.result == READY
    assert "NOTE: Ask @someone about #7" in desk.log


def test_the_verdict_is_given_on_the_whole_change_and_every_earlier_review(desk: Desk) -> None:
    desk.has_got_to(checklist=CHECKLIST)
    desk.answers = [READY]
    ship.Judge().act(desk.context)
    for part in (f"from {OLD_CODE} to {ACCEPTED}", "Attempt 1, Enforcer: REJECT", "x was 5",
                 "Attempt 2, Enforcer: PASS", "Attempt 2, Code Reviewer: PASS"):
        assert part in desk.prompts[0]


def test_hold_ends_the_run_for_good(desk: Desk) -> None:
    desk.has_got_to(checklist=CHECKLIST)
    desk.answers = [HOLD, READY]
    for _ in range(2):  # running it again doesn't get a second opinion
        with pytest.raises(FOR_GOOD, match="not ready: The guide is wrong"):
            ship.Judge().act(desk.context)
    assert len(desk.prompts) == 1


def test_a_verdict_from_an_agent_that_changed_the_code_does_not_count(desk: Desk) -> None:
    desk.has_got_to(checklist=CHECKLIST)
    desk.answers, desk.agent_leaves = [READY], OTHER_CODE
    with pytest.raises(FOR_NOW, match="not what Build accepted"):
        ship.Judge().act(desk.context)
    assert desk.record.result == {}


# Prepare


def test_the_commit_holds_the_accepted_code_on_the_contracts_commit(written: Desk) -> None:
    assert written.record.commit == f"Set x to 2: {ACCEPTED} on {BASE}"


def test_preparing_sends_nothing(written: Desk) -> None:
    assert written.git.server == {"main": BASE} and written.host.pulls == []
    assert "Nothing has been sent yet" in written.log


def test_the_audit_trail_gets_the_commit_and_the_texts_fingerprint(written: Desk) -> None:
    text = hashlib.sha256(written.text_file.read_bytes()).hexdigest()
    assert written.outputs[-1].digests == (written.record.commit, text)


def test_code_that_changed_before_prepare_is_not_committed(desk: Desk) -> None:
    desk.has_got_to(checklist=CHECKLIST, result=READY)
    desk.git.code = OTHER_CODE
    with pytest.raises(FOR_NOW, match="not what Build accepted"):
        ship.Prepare().act(desk.context)
    assert desk.record.commit == "" and not desk.text_file.exists()


def test_the_pull_request_says_what_was_and_was_not_checked(desk: Desk) -> None:
    unchecked = [{"what": "A real server", "matters": False}]
    desk.has_got_to(checklist=CHECKLIST, result={**READY, "not_checked": unchecked})
    ship.Prepare().act(desk.context)
    for part in ("# Set x to 2\n", "- x is 2", f"See {FILE} line 1: It is set here",
                 "- A real server", "have not been run",
                 f"From `{BRANCH}` into `main`", f"made from `{BASE}`"):
        assert part in desk.text


def test_nobody_is_notified_and_no_issue_is_closed(written: Desk) -> None:
    outside, inside = _outside_and_inside_blocks(written.text)
    assert "@" not in outside and "#12" not in outside and "#7" not in outside
    assert "tell @someone. Fixes #12" in inside and "Ask @someone about #7" in inside


# Open the pull request


def test_only_opening_and_merging_wait_for_the_owner() -> None:
    assert [stage.value for stage in release.runbook.definition if stage.gated] == [
        "open-pr", "merge"]


def test_what_is_opened_is_what_the_owner_approved(written: Desk) -> None:
    approved = ship.OpenPullRequest().for_approval(written.context)
    ship.OpenPullRequest().act(written.context)
    [sent] = written.host.said
    assert f"# {sent['title']}\n\n{sent['body']}" == approved == written.text
    assert (sent["branch"], sent["into"]) == (BRANCH, "main")
    assert written.git.server[BRANCH] == written.record.commit
    assert written.record.url == written.host.pulls[0].url


def test_a_text_cut_for_the_host_is_cut_before_the_owner_reads_it(desk: Desk) -> None:
    desk.host.longest = 400
    desk.has_got_to(checklist=CHECKLIST, result=READY)
    ship.Prepare().act(desk.context)
    approved = ship.OpenPullRequest().for_approval(desk.context)
    ship.OpenPullRequest().act(desk.context)
    body = desk.host.said[0]["body"]
    assert len(body) <= 400 and approved.endswith(body)
    assert "only 400 characters fit here" in body


@pytest.mark.parametrize("edited", [b"# Something else\n", None])
def test_a_text_that_changed_since_it_was_written_is_not_sent(
    written: Desk, edited: bytes | None,
) -> None:
    before = written.text_file.read_bytes()
    if edited is None:
        written.text_file.unlink()
    else:
        written.text_file.write_bytes(edited)
    with pytest.raises(FOR_NOW, match="has changed since"):
        ship.OpenPullRequest().for_approval(written.context)
    with pytest.raises(FOR_NOW, match="has changed since"):
        ship.OpenPullRequest().act(written.context)
    assert BRANCH not in written.git.server and written.host.pulls == []

    written.text_file.write_bytes(before)  # "Put it back", it says
    ship.OpenPullRequest().act(written.context)
    assert len(written.host.pulls) == 1


def test_opening_again_never_opens_a_second_one(opened: Desk) -> None:
    url = opened.record.url
    ship.OpenPullRequest().act(opened.context)
    assert len(opened.host.pulls) == 1 and opened.record.url == url


def test_if_opening_fails_after_the_push_the_same_run_carries_on(
    written: Desk, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(**_: str) -> str:
        raise PreIssuanceFailure("the host is down")

    with monkeypatch.context() as broken:
        broken.setattr(written.host, "create", fail)
        with pytest.raises(FOR_NOW, match="the host is down"):
            ship.OpenPullRequest().act(written.context)
    assert written.git.server[BRANCH] == written.record.commit
    ship.OpenPullRequest().act(written.context)
    assert len(written.host.pulls) == 1


def _someone_elses_branch(desk: Desk) -> None:
    desk.git.server[BRANCH] = "their-commit"


def _someone_elses_pull_request(desk: Desk) -> None:
    desk.host.pulls = [PullRequest("https://hub.example/9", True, "their-commit")]


def _a_closed_pull_request(desk: Desk) -> None:
    desk.host.pulls = [PullRequest("https://hub.example/9", False, desk.record.commit)]


@pytest.mark.parametrize("use", [
    _someone_elses_branch, _someone_elses_pull_request, _a_closed_pull_request])
def test_a_branch_already_used_for_something_else_stops_it(
    written: Desk, use: Callable[[Desk], None],
) -> None:
    use(written)
    server, pulls = dict(written.git.server), list(written.host.pulls)
    with pytest.raises(FOR_NOW, match="already been used for something else"):
        ship.OpenPullRequest().act(written.context)
    assert (written.git.server, written.host.pulls) == (server, pulls)


def test_a_commit_that_does_not_hold_the_reviewed_code_ends_the_run(written: Desk) -> None:
    written.git.trees[written.record.commit] = OTHER_CODE
    with pytest.raises(FOR_GOOD, match="does not hold the code that was reviewed"):
        ship.OpenPullRequest().act(written.context)
    assert BRANCH not in written.git.server


def test_nothing_is_sent_if_the_copy_now_points_at_another_repo(written: Desk) -> None:
    written.git.wrong_repo = ["it is a copy of another project"]
    with pytest.raises(FOR_NOW, match="another project"):
        ship.OpenPullRequest().act(written.context)
    assert BRANCH not in written.git.server and written.host.pulls == []


def test_nothing_is_sent_by_a_worker_that_lost_the_run(written: Desk) -> None:
    written.ours = False
    with pytest.raises(LeaseLostError):
        ship.OpenPullRequest().act(written.context)
    assert BRANCH not in written.git.server and written.host.pulls == []


@pytest.mark.parametrize("moved", [True, False])
def test_main_moving_on_is_only_a_warning(written: Desk, moved: bool) -> None:
    if moved:
        written.git.server["main"] = NEWER
    ship.OpenPullRequest().act(written.context)
    assert len(written.host.pulls) == 1
    assert ("main has moved since" in written.log) is moved


def test_a_server_that_does_not_answer_is_not_said_to_have_moved(written: Desk) -> None:
    del written.git.server["main"]
    ship.OpenPullRequest().act(written.context)
    assert "Could not check whether main has moved" in written.log
    assert "has not seen the two together" not in written.log


# Merge


def test_the_reviewed_commit_is_merged_once_the_checks_have_passed(opened: Desk) -> None:
    shown = ship.MergePullRequest().for_approval(opened.context)
    for part in ("into main", "Set x to 2", opened.record.url, "All checks passed."):
        assert part in shown
    assert opened.host.merged == []  # asking is not merging
    ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == [(opened.record.url, opened.record.commit)]


def test_failed_checks_leave_nothing_to_approve(opened: Desk) -> None:
    opened.host.now = Standing(problem="checks failed")
    with pytest.raises(FOR_NOW, match="checks failed"):
        ship.MergePullRequest().for_approval(opened.context)
    with pytest.raises(FOR_NOW, match="checks failed. Nothing was merged"):
        ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == []


RUNNING = Standing(problem="checks are still running", waiting=True)
FINE = Standing(checks="All checks passed.")
NO_ANSWER = "the host is down"


@pytest.fixture
def looks(opened: Desk, monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[float]]:
    """Says what each look at the pull request finds. The last goes on for good, and
    waiting takes no time."""
    def plan(*found: Standing | str) -> list[float]:
        clock, left = [0.0], list(found)

        def standing(url: str, commit: str) -> Standing:
            now = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(now, str):
                raise PreIssuanceFailure(now)
            return now

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        monkeypatch.setattr(opened.host, "standing", standing)
        monkeypatch.setattr(
            ship, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
        return clock
    return plan


def test_the_owner_can_approve_while_the_checks_are_running(
    opened: Desk, looks: Callable[..., list[float]],
) -> None:
    looks(RUNNING, RUNNING, RUNNING, FINE)
    shown = ship.MergePullRequest().for_approval(opened.context)
    assert "You can approve now: it will only be merged if they pass." in shown
    assert opened.host.merged == []
    ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == [(opened.record.url, opened.record.commit)]
    assert opened.log.count("checks are still running") == 1  # not at every look


@pytest.mark.parametrize("problem", ["checks failed", CHANGED, CLOSED])
def test_an_early_yes_is_no_good_if_the_wait_ends_badly(
    opened: Desk, looks: Callable[..., list[float]], problem: str,
) -> None:
    looks(RUNNING, Standing(problem=problem))
    with pytest.raises(FOR_NOW, match="Nothing was merged"):
        ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == [] and problem in opened.log


def test_a_check_that_starts_when_another_ends_is_waited_for_too(
    opened: Desk, looks: Callable[..., list[float]],
) -> None:
    looks(RUNNING, FINE, RUNNING, Standing(problem="checks failed"))
    with pytest.raises(FOR_NOW, match="checks failed. Nothing was merged"):
        ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == []


def test_a_look_that_gets_no_answer_does_not_end_the_wait(
    opened: Desk, looks: Callable[..., list[float]],
) -> None:
    looks(RUNNING, NO_ANSWER, NO_ANSWER, FINE)
    ship.MergePullRequest().act(opened.context)
    assert len(opened.host.merged) == 1


def test_the_wait_ends_if_the_host_stays_away(
    opened: Desk, looks: Callable[..., list[float]],
) -> None:
    clock = looks(RUNNING, NO_ANSWER)
    with pytest.raises(FOR_NOW, match="the host is down. Nothing was merged"):
        ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == [] and clock[0] < 120


def test_checks_that_never_finish_are_not_waited_for_for_ever(
    opened: Desk, looks: Callable[..., list[float]],
) -> None:
    clock = looks(RUNNING)
    with pytest.raises(FOR_NOW, match="It has waited long enough. Nothing was merged"):
        ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == [] and clock[0] >= 3600


def test_a_worker_that_lost_the_run_while_waiting_merges_nothing(
    opened: Desk, looks: Callable[..., list[float]],
) -> None:
    looks(RUNNING, FINE)
    opened.ours = False
    with pytest.raises(LeaseLostError):
        ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == []


@pytest.mark.parametrize("now", [RUNNING, FINE])
def test_another_pull_request_waiting_to_be_merged_is_a_warning(
    opened: Desk, now: Standing,
) -> None:
    opened.host.now, opened.host.open = now, ["Fix the lamp (https://hub.example/9)"]
    shown = ship.MergePullRequest().for_approval(opened.context)
    assert "WARNING: also waiting to be merged into main" in shown
    assert "- Fix the lamp (https://hub.example/9)" in shown


def test_the_warning_never_stops_the_merge(opened: Desk) -> None:
    opened.host.open = "the list is down"
    shown = ship.MergePullRequest().for_approval(opened.context)
    assert "can't tell if anything else is waiting to be merged: the list is down" in shown
    ship.MergePullRequest().act(opened.context)
    assert len(opened.host.merged) == 1


def test_no_warning_without_another_pull_request(opened: Desk) -> None:
    assert "WARNING" not in ship.MergePullRequest().for_approval(opened.context)


def test_a_check_that_fails_after_the_owner_looked_stops_the_merge(opened: Desk) -> None:
    stage = ship.MergePullRequest()
    stage.for_approval(opened.context)
    opened.host.now = Standing(problem="checks failed")
    with pytest.raises(FOR_NOW, match="Nothing was merged"):
        stage.act(opened.context)
    assert opened.host.merged == []


def test_a_merge_the_owner_made_themselves_is_enough(opened: Desk) -> None:
    opened.host.now = Standing(merged=True)
    assert "It is already merged." in ship.MergePullRequest().for_approval(opened.context)
    ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == []


def test_nothing_is_merged_by_a_worker_that_lost_the_run(opened: Desk) -> None:
    opened.ours = False
    with pytest.raises(LeaseLostError):
        ship.MergePullRequest().act(opened.context)
    assert opened.host.merged == []


def test_the_host_is_only_asked_now_and_then(
    opened: Desk, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(ship, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    stage = ship.MergePullRequest()
    opened.host.down = "the host is down"
    with pytest.raises(FOR_NOW, match="the host is down"):
        stage.for_approval(opened.context)
    opened.host.down = ""
    clock[0] += 1
    with pytest.raises(FOR_NOW, match="the host is down"):  # what it said a second ago
        stage.for_approval(opened.context)
    clock[0] += 3600
    assert "All checks passed." in stage.for_approval(opened.context)


# The text


def _outside_and_inside_blocks(text: str) -> tuple[str, str]:
    """The text a host acts on, and the text it only shows. A block ends at a line that
    is only `, and at least as many as it began with."""
    outside: list[str] = []
    inside: list[str] = []
    fence = ""
    for line in text.splitlines():
        if fence:
            if line.strip("`") == "" and len(line) >= len(fence):
                fence = ""
            else:
                inside.append(line)
        elif line.startswith("```"):
            fence = line[:len(line) - len(line.lstrip("`"))]
        else:
            outside.append(line)
    assert not fence, "a code block is left open"
    return "\n".join(outside), "\n".join(inside)


@pytest.mark.parametrize("words", [
    "```\n@someone\n```", "`````\nFixes #12", "~~~\n@someone", "a ```` b\n\n@someone"])
def test_words_cannot_end_their_own_code_block(words: str) -> None:
    outside, inside = _outside_and_inside_blocks(ship._block([words]))
    assert outside == "" and inside == words


def test_a_long_line_is_wrapped_and_no_word_is_lost() -> None:
    words = " ".join(f"word{number}" for number in range(100)) + " " + "x" * 200
    _, inside = _outside_and_inside_blocks(ship._block([words]))
    assert inside.split() == words.split()
    assert all(len(line) <= 90 for line in inside.splitlines()[:-1])


LONG = "# Title\n\n## Asked\n\n````text\n" + "an \U0001f600 line\n" * 60 + "````\n\nThe end\n"


def test_a_cut_text_fits_says_so_and_leaves_no_block_open() -> None:
    for longest in range(200, 260):  # so that the cut falls at every place in a line
        title, body = ship._split(ship._fit(LONG, longest))
        assert title == "Title"
        assert len(body.encode("utf-16-le")) // 2 <= longest  # an emoji is two
        outside, inside = _outside_and_inside_blocks(body)
        assert f"only {longest} characters fit here" in outside and "The end" not in outside
        assert "an \U0001f600 line" in inside


def test_a_cut_text_fits_when_its_fence_is_long() -> None:
    fence = "`" * 20
    text = f"# Title\n\n## Asked\n\n{fence}text\n" + "a line\n" * 60 + f"{fence}\n\nThe end\n"
    for longest in range(80, 160):
        _, body = ship._split(ship._fit(text, longest))
        assert len(body) <= longest
        outside, _ = _outside_and_inside_blocks(body)
        assert f"only {longest} characters fit here" in outside


def test_a_text_that_just_fits_is_left_as_it_is() -> None:
    exactly = len(ship._split(LONG)[1].encode("utf-16-le")) // 2
    assert ship._fit(LONG, exactly) == ship._fit(LONG, None) == LONG
    assert ship._fit(LONG, exactly - 1) != LONG


@pytest.mark.parametrize(("repo", "host"), [
    ("https://dev.azure.com/org/app/_git/tool", AzureDevOps),
    ("https://github.com/me/tool", GitHub),
    ("https://git.company.example/me/tool", GitHub),
])
def test_the_address_says_which_host_it_is(tmp_path: Path, repo: str, host: type) -> None:
    assert isinstance(ship.host_for(repo, tmp_path, ("gh",), ("az",)), host)
