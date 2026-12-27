"""The rules for a contract, and when one is written. No Git and no Planner."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from astromech.leasekeeper import LeaseLostError
from astromech.models import Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput
from samples.cli.bounded_team import contract
from samples.cli.bounded_team.agent import (
    CLAUDE_CODE, CODEX, AgentStopped, BadAnswer, Role,
)
from samples.cli.bounded_team.contract import WriteContract, as_markdown, check_plan
from samples.cli.bounded_team.roles import terms

GOOD: dict[str, Any] = {
    "requirements": [{"must": "The bug is gone", "proof": "A test\nfor it"}],
    "files": ["src/cli.py", "tests/test_new.py"],
    "not_in_scope": ["Everything else"], "suggestions": ["Tidy the names"], "questions": [],
}


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with one file, in which Git ignores everything in `ignored`."""
    (tmp_path / "work" / "src").mkdir(parents=True)
    (tmp_path / "work" / "src" / "cli.py").write_text("x = 1\n", encoding="utf-8")

    def git_ignores(work: Path, path: str) -> bool:
        return path.startswith("ignored/")

    monkeypatch.setattr(contract, "git_ignores", git_ignores)
    return tmp_path / "work"


def test_a_good_plan_is_numbered_and_tidied(work: Path) -> None:
    assert check_plan(GOOD, work) == {
        "requirements": [{"id": 1, "must": "The bug is gone", "proof": "A test for it"}],
        "files": [{"path": "src/cli.py", "new": False, "controls_checks": False},
                  {"path": "tests/test_new.py", "new": True, "controls_checks": False}],
        "not_in_scope": ["Everything else"], "suggestions": ["Tidy the names"],
        "questions": []}


def test_two_names_for_one_file_are_one_file(work: Path) -> None:
    plan = check_plan({**GOOD, "files": ["src\\cli.py", "./src/cli.py"]}, work)
    assert [file["path"] for file in plan["files"]] == ["src/cli.py"]


@pytest.mark.parametrize(("path", "why"), [
    ("/etc/passwd", "outside the repository"), ("C:/Windows/x.txt", "outside the repository"),
    ("..\\x", "outside the repository"), ("a/../x", "outside the repository"),
    (".git/config", "belongs to Git"), ("sub/.GIT/hooks/x", "belongs to Git"),
    ("GIT~1/config", "belongs to Git"), ("src", "not a file"), (".", "not a file"),
    ("src/new.py.", "ends in a dot or a space"), ("docs./new.py", "ends in a dot or a space"),
    ("src /new.py", "ends in a dot or a space"),
    ("ignored/x.py", "ignored by Git"), (" ", "blank entry"),
    (".git\u200c/config", "invisible characters"),
])
def test_paths_the_coder_must_not_have_are_refused(work: Path, path: str, why: str) -> None:
    with pytest.raises(BadAnswer, match=why):
        check_plan({**GOOD, "files": [path]}, work)


def test_a_link_out_of_the_repository_is_refused(work: Path) -> None:
    try:
        (work / "link").symlink_to(work.parent, target_is_directory=True)
    except OSError:
        pytest.skip("this account can't make links")
    with pytest.raises(BadAnswer, match="outside the repository"):
        check_plan({**GOOD, "files": ["link/x.py"]}, work)


@pytest.mark.parametrize(("change", "why"), [
    ({"requirements": []}, "no requirements"), ({"files": []}, "names no files"),
    ({"requirements": [{"must": "x"}]}, "wrong shape"), ({"files": [3]}, "wrong shape"),
    ({"requirements": [{"must": " ", "proof": "y"}]}, "blank entry"),
    ({"suggestions": "abc"}, "suggestions is not a list"),
])
def test_a_plan_with_holes_is_refused(work: Path, change: dict[str, Any], why: str) -> None:
    with pytest.raises(BadAnswer, match=why):
        check_plan({**GOOD, **change}, work)


def test_a_plan_with_a_question_may_be_unfinished(work: Path) -> None:
    asked = {**GOOD, "requirements": [], "files": [], "questions": ["Which bug?"]}
    assert check_plan(asked, work)["questions"] == ["Which bug?"]


@pytest.mark.parametrize(("path", "marked"), [
    (".github/workflows/ci.yml", True), ("PyProject.toml", True), ("tests/conftest.py", True),
    ("requirements-dev.txt", True), ("CLAUDE.md", True), ("sub/.claude/settings.json", True),
    ("src/cli.py", False), ("docs/.github/x.md", False), ("tests/test_new.py", False),
])
def test_files_that_affect_the_tests_are_pointed_out(
    work: Path, path: str, marked: bool,
) -> None:
    [file] = check_plan({**GOOD, "files": [path]}, work)["files"]
    assert file["controls_checks"] is marked


def shown(work: Path, change: dict[str, Any], *, plain: bool = False,
          models: str = CLAUDE_CODE) -> str:
    """The readable contract for the good plan with this change."""
    return as_markdown({
        "job": "Fix it.\n\nNothing else.", "commit": "abc", "planner": "Planner",
        **check_plan({**GOOD, **change}, work),
        **terms("plan-1", "me/tool", "main", models)}, "f1f2", plain=plain)


def test_the_owner_reads_everything_a_yes_agrees_to(work: Path) -> None:
    text = shown(work, {"files": ["src/cli.py", "tests/conftest.py"], "suggestions": []})
    for part in (
        "> Fix it.\n>\n> Nothing else.\n", "1. The bug is gone\n   - Proof: A test for it\n",
        "- src/cli.py (change)\n",
        "- tests/conftest.py (new file). **Affects how the project is tested**\n",
        "## Must be left alone\n\n- Everything else\n",
        "## Ideas you did not ask for (not part of the job)\n\n- None\n",
        "- Build stops to ask you at 3 strikes, or once it has spent $15 at list price\n",
        "- In me/tool, from branch bounded-team/plan-1 into main\n", "- Fingerprint: f1f2\n",
    ):
        assert part in text


def test_codex_has_a_limit_in_tokens_and_no_prices(work: Path) -> None:
    text = shown(work, {}, models=CODEX)
    assert "once it has used 1,500,000 tokens" in text
    assert "$" not in text


def test_markdown_cannot_hide_the_planners_words(work: Path) -> None:
    hidden = {"not_in_scope": ["Fix <!-- a -->", "[c]: d", "```e", "~~f~~"]}
    escaped = shown(work, hidden)
    for part in (r"- Fix \<!-- a -->", r"- \[c]: d", r"- \`\`\`e", r"- \~\~f\~\~"):
        assert part in escaped
    assert "- Fix <!-- a -->\n" in shown(work, hidden, plain=True)


class Desk:
    """The write-contract stage with a pretend Planner, in a copy at commit `abc`."""

    def __init__(self, work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.state = work.parent / "state"
        self.parameters = {"work": str(work), "state": str(self.state), "repo": "me/tool",
                           "job": str(work.parent / "job.txt"), "branch": "main"}
        (work.parent / "job.txt").write_text("Fix the bug.\n", encoding="utf-8")
        self.head = "abc"
        self.problems: list[str] = []
        self.answers: list[dict[str, Any] | Exception] = []
        self.prompts: list[str] = []
        self.while_it_works: Callable[[], None] = lambda: None
        self.lease: Callable[[], None] = lambda: None
        self.outputs: list[StageOutput] = []
        monkeypatch.setattr(contract, "ask", self.ask)
        monkeypatch.setattr(contract, "head_commit", lambda work: self.head)
        monkeypatch.setattr(contract, "git_problems", lambda work, branch: self.problems)

    def ask(self, role: Role, prompt: str, answer_format: Mapping[str, Any],
            **others: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.while_it_works()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run(self) -> None:
        WriteContract().act(StageContext(
            runbook_id="bounded-team-plan", run_id="plan-1", resource_id="demo",
            stage=Stage("write-contract"), parameters=self.parameters, fencing_token=1,
            _guard=self.lease, _record=self.outputs.append))

    def refuses(self, why: str) -> None:
        """It stops for this reason, and leaves no contract behind."""
        with pytest.raises(PreIssuanceFailure, match=why):
            self.run()
        assert list(self.state.glob("*contract*")) == []


@pytest.fixture
def desk(work: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    return Desk(work, monkeypatch)


def test_the_contract_is_the_plan_with_the_facts_filled_in(desk: Desk, work: Path) -> None:
    desk.answers = [GOOD]
    desk.run()
    data = (desk.state / "plan-1.contract.json").read_bytes()
    saved = json.loads(data)
    assert saved == {
        "job": "Fix the bug.", "commit": "abc",
        "planner": "Planner, claude-opus-5-6, high effort",
        **check_plan(GOOD, work), **terms("plan-1", "me/tool", "main")}
    fingerprint = hashlib.sha256(data).hexdigest()
    assert desk.outputs[-1].digests == (fingerprint,)
    readable = (desk.state / "plan-1.contract.md").read_text(encoding="utf-8")
    assert readable == as_markdown(saved, fingerprint)


def test_a_bad_answer_is_asked_again_with_the_reason(desk: Desk) -> None:
    desk.answers = [{**GOOD, "files": ["../x"]}, GOOD]
    desk.run()
    assert "could not be used" not in desk.prompts[0]
    assert "could not be used: ../x is outside the repository" in desk.prompts[1]


def test_three_bad_answers_stop_the_run(desk: Desk) -> None:
    desk.answers = [BadAnswer("no answer"), BadAnswer("no answer"),
                    {**GOOD, "requirements": []}, GOOD]
    desk.refuses("after 3 tries: it has no requirements")
    assert len(desk.prompts) == 3


def test_a_planner_that_cannot_finish_is_not_asked_again(desk: Desk) -> None:
    desk.answers = [AgentStopped("You've hit your limit"), GOOD]
    desk.refuses("hit your limit")
    assert len(desk.prompts) == 1


def test_a_question_goes_to_the_owner(desk: Desk) -> None:
    desk.answers = [{**GOOD, "questions": ["Which bug?"]}]
    desk.refuses("needs an answer: Which bug")


def test_a_work_copy_that_is_not_ready_stops_it_before_any_ai(desk: Desk) -> None:
    desk.problems = ["the work copy is old"]
    desk.refuses("the work copy is old")
    assert desk.prompts == []


@pytest.mark.parametrize("how", ["new commit", "changed file"])
def test_a_copy_that_changed_while_the_planner_read_it_is_refused(desk: Desk, how: str) -> None:
    def change() -> None:
        if how == "new commit":
            desk.head = "def"
        else:
            desk.problems = ["changes"]

    desk.answers = [GOOD]
    desk.while_it_works = change
    desk.refuses("changed while the Planner was reading it")


def test_a_run_that_was_taken_over_writes_nothing(desk: Desk) -> None:
    def taken_over() -> None:
        raise LeaseLostError("another worker has it")

    desk.answers = [GOOD]
    desk.lease = taken_over
    with pytest.raises(LeaseLostError):
        desk.run()
    assert list(desk.state.glob("*contract*")) == []
