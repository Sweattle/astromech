"""The bounded team's setup check, on real Git folders and a pretend Claude."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from astromech.models import Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput
from samples.cli.bounded_team import setupcheck
from samples.cli.bounded_team.candidate import begin_work
from samples.cli.bounded_team.setupcheck import CheckSetup, repo_problems
from tests.bounded_team import commit, git, make_work_copy

pytestmark = pytest.mark.io


def _claude_that_prints(text: str) -> tuple[str, ...]:
    """A command that prints `text`, whatever it is asked."""
    return (sys.executable, "-c", f"print({text!r})")


SIGNED_IN = _claude_that_prints('{"loggedIn": true}')
SIGNED_OUT = _claude_that_prints('{"loggedIn": false}')


@pytest.fixture
def work(tmp_path: Path) -> Path:
    return make_work_copy(tmp_path)


def _check(work: Path, state: Path, *, claude: tuple[str, ...] = SIGNED_IN,
           run_id: str = "plan-1", outputs: list[StageOutput] | None = None,
           changes: dict[str, str] | None = None) -> None:
    kept: list[StageOutput] = [] if outputs is None else outputs
    CheckSetup(claude).act(StageContext(
        runbook_id="bounded-team-plan", run_id=run_id, resource_id="demo",
        stage=Stage("check-setup"), parameters={
            "work": str(work), "state": str(state), "job": str(state.parent / "job.txt"),
            "repo": str(work.parent / "original"), "branch": "main",
            **(changes or {})},
        fencing_token=1, _guard=lambda: None, _record=kept.append))


def test_a_ready_setup_passes_and_records_thecommit(work: Path, tmp_path: Path) -> None:
    outputs: list[StageOutput] = []
    _check(work, tmp_path / "state", outputs=outputs)
    head = git(work, "rev-parse", "HEAD")
    assert [output.text for output in outputs] == [f"work copy at {head}"]


def test_the_log_says_which_models_will_be_used(work: Path, tmp_path: Path) -> None:
    _check(work, tmp_path / "state", changes={
        "crew": "coder=claude-mine, enforcer=claude-mine"})
    log = (tmp_path / "state" / "plan-1.log").read_text(encoding="utf-8")
    assert "Coder claude-mine, Enforcer claude-mine, Code Reviewer claude-opus-5-6" in log
    assert "same model as the Enforcer," in log and "Lens Temper" not in log


def test_geminis_model_is_the_same_one_at_another_effort(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(setupcheck, "ai_problems", lambda *_: [])
    monkeypatch.setattr(setupcheck, "unknown_models", lambda *_: [])
    _check(work, tmp_path / "state", changes={
        "models": "Gemini", "crew": "coder=gemini-4-neon:low, enforcer=gemini-4-neon:high"})
    log = (tmp_path / "state" / "plan-1.log").read_text(encoding="utf-8")
    assert "same model as the Enforcer," in log


def test_a_model_that_cannot_be_one_is_refused(work: Path, tmp_path: Path) -> None:
    with pytest.raises(PreIssuanceFailure, match="coder: give the full name"):
        _check(work, tmp_path / "state", changes={"crew": "coder=opus"})


def test_uncommitted_changes_are_refused(work: Path, tmp_path: Path) -> None:
    (work / "leftover.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PreIssuanceFailure, match="changes that aren't committed"):
        _check(work, tmp_path / "state")


def test_a_work_copy_that_is_not_at_main_is_refused(work: Path, tmp_path: Path) -> None:
    commit(work, "something else")
    with pytest.raises(PreIssuanceFailure, match="not at the latest main"):
        _check(work, tmp_path / "state")


def test_a_clean_work_copy_is_brought_up_to_date(work: Path, tmp_path: Path) -> None:
    commit(tmp_path / "original", "something new")
    _check(work, tmp_path / "state")
    assert git(work, "rev-parse", "HEAD") == git(tmp_path / "original", "rev-parse", "main")


def test_a_work_copy_with_changes_is_left_where_it_is(work: Path, tmp_path: Path) -> None:
    before = git(work, "rev-parse", "HEAD")
    commit(tmp_path / "original", "something new")
    (work / "leftover.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PreIssuanceFailure, match="changes that aren't committed"):
        _check(work, tmp_path / "state")
    assert git(work, "rev-parse", "HEAD") == before


def _left_by_a_job(work: Path) -> None:
    begin_work(work, git(work, "rev-parse", "HEAD"))
    (work / "src" / "cli.py").write_text("x = 2\n", encoding="utf-8")
    (work / "new").mkdir()
    (work / "new" / "file.py").write_text("y = 1\n", encoding="utf-8")


def test_what_the_last_job_left_is_kept_and_cleared(work: Path, tmp_path: Path) -> None:
    _left_by_a_job(work)
    commit(tmp_path / "original", "something new")
    _check(work, tmp_path / "state")
    assert git(work, "status", "--porcelain") == ""
    assert git(work, "rev-parse", "HEAD") == git(tmp_path / "original", "rev-parse", "main")
    branch = git(work, "for-each-ref", "--format=%(refname:short)", "refs/heads/set-aside")
    assert git(work, "show", f"{branch}:src/cli.py") == "x = 2"
    assert git(work, "show", f"{branch}:new/file.py") == "y = 1"
    assert branch in (tmp_path / "state" / "plan-1.log").read_text(encoding="utf-8")


def test_changes_made_after_the_copy_was_cleared_are_a_persons(
    work: Path, tmp_path: Path,
) -> None:
    _left_by_a_job(work)
    _check(work, tmp_path / "state")
    (work / "mine.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PreIssuanceFailure, match="changes that aren't committed"):
        _check(work, tmp_path / "state")
    assert (work / "mine.txt").exists()


def test_nothing_is_cleared_in_a_copy_of_another_repo(work: Path, tmp_path: Path) -> None:
    _left_by_a_job(work)
    with pytest.raises(PreIssuanceFailure, match="not of someone/else"):
        _check(work, tmp_path / "state", changes={"repo": "someone/else"})
    assert (work / "new" / "file.py").exists()


def test_the_team_works_from_the_branch_it_is_given(work: Path, tmp_path: Path) -> None:
    git(tmp_path / "original", "switch", "-q", "-c", "next")
    commit(tmp_path / "original", "only on next")
    _check(work, tmp_path / "state", changes={"branch": "next"})
    assert git(work, "rev-parse", "HEAD") == git(tmp_path / "original", "rev-parse", "next")


@pytest.mark.parametrize(("changes", "message"), [
    ({"repo": "someone/else"}, "not of someone/else"),
    ({"repo": " "}, "--parameter repo="),
    ({"branch": "gone"}, "could not get the latest gone"),
])
def test_what_the_project_gives_is_checked(
    work: Path, tmp_path: Path, changes: dict[str, str], message: str,
) -> None:
    with pytest.raises(PreIssuanceFailure, match=message):
        _check(work, tmp_path / "state", changes=changes)


@pytest.mark.parametrize(("origin", "repo", "same"), [
    ("https://github.com/Me/tool.git", "https://github.com/me/tool/", True),
    ("https://dev.azure.com/me/app/_git/tool", "https://dev.azure.com/me/app/_git/tool", True),
    ("https://me@dev.azure.com/me/app/_git/tool", "https://dev.azure.com/me/app/_git/tool", True),
    ("git@example.com:me/tool.git", "git@example.com:me/tool", True),
    ("https://github.com/me/tool", "https://github.com/me/tool.git", True),
    ("https://github.com/me/tool.git", "https://github.com/me/other", False),
    ("https://github.com/me/tool.git", "https://example.com/me/tool", False),
    ("https://github.com/me/tool.git", "me/tool", False),
])
def test_the_work_copy_must_be_of_that_repo(
    work: Path, origin: str, repo: str, same: bool,
) -> None:
    git(work, "remote", "set-url", "origin", origin)
    assert (repo_problems(work, repo) == []) is same


def test_a_work_copy_without_its_own_identity_is_refused(
    work: Path, tmp_path: Path,
) -> None:
    git(work, "config", "--unset", "user.email")
    with pytest.raises(PreIssuanceFailure, match="no Git identity of its own"):
        _check(work, tmp_path / "state")


def test_a_folder_that_is_not_a_git_copy_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PreIssuanceFailure, match="is not a Git copy"):
        _check(tmp_path / "nowhere", tmp_path / "state")


def test_state_inside_the_work_copy_is_refused(work: Path) -> None:
    with pytest.raises(PreIssuanceFailure, match="state folder is inside"):
        _check(work, work / ".git" / "state")


def test_running_from_inside_the_work_copy_is_refused(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(setupcheck, "_THIS_FILE", work.resolve() / "setupcheck.py")
    with pytest.raises(PreIssuanceFailure, match="running from inside the work copy"):
        _check(work, tmp_path / "state")


@pytest.mark.parametrize(("claude", "message"), [
    (SIGNED_OUT, "Claude Code is signed out"),
    (_claude_that_prints("something odd"), "could not check whether Claude is signed in"),
    (("no-such-command-here",), "Claude Code isn't installed"),
])
def test_claude_must_be_installed_and_signed_in(
    work: Path, tmp_path: Path, claude: tuple[str, ...], message: str,
) -> None:
    with pytest.raises(PreIssuanceFailure, match=message):
        _check(work, tmp_path / "state", claude=claude)


def test_every_problem_is_listed_at_once(work: Path, tmp_path: Path) -> None:
    (work / "leftover.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PreIssuanceFailure) as failure:
        _check(work, tmp_path / "state", claude=SIGNED_OUT)
    log = (tmp_path / "state" / "plan-1.log").read_text(encoding="utf-8")
    for problem in ("aren't committed", "signed out"):
        assert problem in str(failure.value)
        assert problem in log


def test_a_run_id_that_is_not_a_file_name_is_refused(work: Path, tmp_path: Path) -> None:
    with pytest.raises(PreIssuanceFailure, match="run-id"):
        _check(work, tmp_path / "state", run_id="../plan")
    assert not (tmp_path / "plan.log").exists()


def test_a_missing_or_empty_job_is_refused(work: Path, tmp_path: Path) -> None:
    (tmp_path / "job.txt").write_text(" \n", encoding="utf-8")
    with pytest.raises(PreIssuanceFailure, match="is empty"):
        _check(work, tmp_path / "state")
    (tmp_path / "job.txt").unlink()
    with pytest.raises(PreIssuanceFailure, match="cannot read the job file"):
        _check(work, tmp_path / "state")
