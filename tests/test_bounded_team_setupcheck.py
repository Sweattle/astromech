"""The bounded team's setup check, on real Git folders and a pretend Claude."""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest

from astromech.cli import main
from astromech.models import Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput
from samples.cli.bounded_team import plan, setupcheck
from samples.cli.bounded_team.setupcheck import CheckSetup


def _claude_that_prints(text: str) -> tuple[str, ...]:
    """A command that prints `text`, whatever it is asked."""
    return (sys.executable, "-c", f"print({text!r})")


SIGNED_IN = _claude_that_prints('{"loggedIn": true}')
SIGNED_OUT = _claude_that_prints('{"loggedIn": false}')


def _git(folder: Path, *command: str) -> str:
    done = subprocess.run(["git", *command], cwd=folder, check=True,
                          capture_output=True, text=True)
    return done.stdout.strip()


def _commit(folder: Path, message: str) -> None:
    _git(folder, "-c", "user.name=T", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A copy of a small repo, ready for the agents."""
    original = tmp_path / "original"
    original.mkdir()
    _git(original, "init", "-q", "-b", "main")
    _commit(original, "first")
    _git(tmp_path, "clone", "-q", str(original), "work")
    copy = tmp_path / "work"
    _git(copy, "config", "user.name", "Someone")
    _git(copy, "config", "user.email", "someone@example.com")
    return copy


def _check(work: Path, state: Path, *, claude: tuple[str, ...] = SIGNED_IN,
           run_id: str = "plan-1", outputs: list[StageOutput] | None = None) -> None:
    kept: list[StageOutput] = [] if outputs is None else outputs
    CheckSetup(claude).act(StageContext(
        runbook_id="bounded-team-plan", run_id=run_id, resource_id="demo",
        stage=Stage("check-setup"), inputs={"work": str(work), "state": str(state)},
        fencing_token=1, _guard=lambda: None, _record=kept.append))


def test_a_ready_setup_passes_and_records_the_commit(work: Path, tmp_path: Path) -> None:
    outputs: list[StageOutput] = []
    _check(work, tmp_path / "state", outputs=outputs)
    commit = _git(work, "rev-parse", "HEAD")
    assert [output.text for output in outputs] == [f"work copy at {commit}"]
    log = (tmp_path / "state" / "plan-1.log").read_text(encoding="utf-8")
    assert f"Setup is ready. The work copy is at {commit[:7]}" in log


def test_uncommitted_changes_are_refused(work: Path, tmp_path: Path) -> None:
    (work / "leftover.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PreIssuanceFailure, match="changes that aren't committed"):
        _check(work, tmp_path / "state")


def test_a_work_copy_that_is_not_at_main_is_refused(work: Path, tmp_path: Path) -> None:
    _commit(work, "something else")
    with pytest.raises(PreIssuanceFailure, match="not at the latest main"):
        _check(work, tmp_path / "state")


def test_a_work_copy_without_its_own_identity_is_refused(
    work: Path, tmp_path: Path,
) -> None:
    _git(work, "config", "--unset", "user.email")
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
    (SIGNED_OUT, "Claude is signed out"),
    (_claude_that_prints("something odd"), "gave no answer"),
    (("no-such-command-here",), "gave no answer"),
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


def test_fix_the_problem_and_the_same_run_carries_on(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = plan.runbook.handler(Stage("check-setup"))
    command = ["run", "--store", "sqlite", "--sqlite-path", str(tmp_path / "state.db"),
               "--runbook", "samples.cli.bounded_team.plan:runbook",
               "--run-id", "plan-1", "--resource", "demo",
               "--input", f"work={work}", "--input", f"state={tmp_path / 'state'}"]

    monkeypatch.setattr(check, "_claude", SIGNED_OUT)
    out = io.StringIO()
    assert main(command, environ={}, stdout=out) == 1
    assert "claude auth login" in out.getvalue()

    monkeypatch.setattr(check, "_claude", SIGNED_IN)
    assert main(command, environ={}, stdout=io.StringIO()) == 0
