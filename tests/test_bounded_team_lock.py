"""Approving and locking the contract, through the real command line."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest

from astromech.cli import main
from astromech.models import Stage
from astromech.operations import PreIssuanceFailure
from samples.cli.bounded_team import plan
from samples.cli.bounded_team.contract import as_markdown
from samples.cli.bounded_team.lock import load_locked
from tests.bounded_team import PretendClaude, make_work_copy

pytestmark = pytest.mark.io

ANSWER = {"requirements": [{"must": "The bug is gone", "proof": "A test"}],
          "files": ["src/cli.py"], "not_in_scope": [], "suggestions": [], "questions": []}

DONE, FAILED, WAITING = 0, 1, 2  # Astromech's exit codes


class PlanRun:
    """One run of the Plan runbook, with a pretend Claude."""

    def __init__(self, folder: Path) -> None:
        self.state = folder / "state"
        self.job = folder / "job.txt"
        self.claude = PretendClaude(folder)
        self.printed = ""
        self._parameters = {"work": make_work_copy(folder), "state": self.state, "job": self.job,
                            "repo": folder / "original", "branch": "main"}
        self._common = ["--store", "sqlite", "--sqlite-path", str(folder / "state.db"),
                        "--runbook", "samples.cli.bounded_team.plan:runbook",
                        "--run-id", "plan-1"]

    def _main(self, *command: str) -> int:
        out = io.StringIO()
        code = main([command[0], *self._common, *command[1:]], environ={}, stdout=out)
        self.printed = out.getvalue()
        return code

    def run(self) -> int:
        parameters = [part for name, value in self._parameters.items()
                      for part in ("--parameter", f"{name}={value}")]
        return self._main("run", "--resource", "demo", *parameters)

    def for_approval(self) -> dict[str, str | None]:
        """What the owner is shown before they say yes."""
        shown: dict[str, str | None] = json.loads(
            self._json("status"))["for_approval"]
        return shown

    def _json(self, command: str) -> str:
        assert self._main(command, "--json") == WAITING
        return self.printed

    def approve(self) -> int:
        return self._main("approve", "--stage", "lock-contract", "--by", "The Owner")

    def file(self, ending: str) -> Path:
        return self.state / f"plan-1.{ending}"


@pytest.fixture
def plan_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PlanRun:
    started = PlanRun(tmp_path)
    for name in ("check-setup", "write-contract"):
        monkeypatch.setattr(plan.runbook.handler(Stage(name)), "_claude",
                            started.claude.command)
    return started


@pytest.fixture
def waiting(plan_run: PlanRun) -> PlanRun:
    """A run whose contract is written and waiting for the owner."""
    plan_run.claude.answer(ANSWER)
    assert plan_run.run() == WAITING
    return plan_run


def test_nothing_is_locked_until_the_owner_approves(waiting: PlanRun) -> None:
    assert waiting.run() == WAITING  # asking again changes nothing
    assert not waiting.file("locked.json").exists()
    assert len(waiting.claude.prompts) == 1

    assert waiting.approve() == DONE
    assert waiting.run() == DONE
    data = waiting.file("locked.json").read_bytes()
    assert data == waiting.file("contract.json").read_bytes()
    fingerprint = hashlib.sha256(data).hexdigest()
    assert "You approved the spec" in waiting.file("log").read_text(encoding="utf-8")
    assert load_locked(waiting.file("locked.json"), fingerprint) == json.loads(data)


def test_the_owner_is_shown_exactly_what_would_be_locked(waiting: PlanRun) -> None:
    shown = waiting.for_approval()
    data = waiting.file("contract.json").read_bytes()
    assert shown["problem"] is None and shown["text"] is not None
    for part in ("1. The bug is gone", hashlib.sha256(data).hexdigest(), "into main"):
        assert part in shown["text"]
    waiting.file("contract.json").write_bytes(data.replace(b"The bug is gone", b"Anything"))
    shown = waiting.for_approval()
    assert shown["text"] is None and "have changed since" in str(shown["problem"])


def test_a_contract_from_before_they_named_their_repo_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "old.locked.json"
    path.write_text('{"publish": {"branch": "a", "into": "main"}}', encoding="utf-8")
    with pytest.raises(PreIssuanceFailure, match="run Plan again"):
        load_locked(path, hashlib.sha256(path.read_bytes()).hexdigest())


@pytest.mark.parametrize("ending", ["contract.json", "contract.md"])
def test_a_contract_edited_after_it_was_written_is_not_locked(
    waiting: PlanRun, ending: str,
) -> None:
    path = waiting.file(ending)
    original = path.read_bytes()
    path.write_bytes(original.replace(b"The bug is gone", b"Anything goes"))
    waiting.approve()
    assert waiting.run() == FAILED
    assert "have changed since the Planner wrote them" in waiting.printed
    assert not waiting.file("locked.json").exists()

    path.write_bytes(original)  # put it back, and the same run carries on
    assert waiting.run() == DONE


@pytest.mark.parametrize("approved_first", [False, True])
def test_swapping_both_files_for_another_contract_is_noticed(
    waiting: PlanRun, approved_first: bool,
) -> None:
    paths = waiting.file("contract.json"), waiting.file("contract.md")
    originals = [path.read_bytes() for path in paths]
    if approved_first:
        assert waiting.approve() == DONE
    contract = json.loads(originals[0])
    contract["requirements"][0]["must"] = "Anything goes"
    data = json.dumps(contract).encode("utf-8")
    paths[0].write_bytes(data)
    paths[1].write_bytes(as_markdown(contract, hashlib.sha256(data).hexdigest()).encode("utf-8"))
    if not approved_first:
        shown = waiting.for_approval()
        assert shown["text"] is None and "have changed since" in str(shown["problem"])
        assert waiting.approve() == DONE
    assert waiting.run() == FAILED
    assert not waiting.file("locked.json").exists()

    for path, original in zip(paths, originals, strict=True):
        path.write_bytes(original)
    assert waiting.run() == DONE


@pytest.mark.parametrize("content", [None, b"", b"not json", b"[]", b"{}"])
def test_a_missing_or_broken_contract_is_not_locked(
    waiting: PlanRun, content: bytes | None,
) -> None:
    if content is None:
        waiting.file("contract.json").unlink()
    else:
        waiting.file("contract.json").write_bytes(content)
    waiting.approve()
    assert waiting.run() == FAILED
    assert not waiting.file("locked.json").exists()


def test_a_locked_contract_that_is_changed_is_refused(waiting: PlanRun) -> None:
    waiting.approve()
    waiting.run()
    path = waiting.file("locked.json")
    fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(PreIssuanceFailure, match="not the contract with that fingerprint"):
        load_locked(path, fingerprint)
    path.unlink()
    with pytest.raises(PreIssuanceFailure, match="no locked contract"):
        load_locked(path, fingerprint)


def test_answer_a_question_and_the_same_run_carries_on(plan_run: PlanRun) -> None:
    plan_run.claude.answer({**ANSWER, "questions": ["Which bug?"]})
    assert plan_run.run() == FAILED
    assert "Which bug?" in plan_run.printed

    plan_run.job.write_text("Fix the bug in cli.py.", encoding="utf-8")
    plan_run.claude.answer(ANSWER)
    assert plan_run.run() == WAITING
    assert "Fix the bug in cli.py." in plan_run.claude.prompts[1]
