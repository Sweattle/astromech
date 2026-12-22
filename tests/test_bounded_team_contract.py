"""The bounded team's write-contract stage, with a pretend Planner."""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from astromech.cli import main
from astromech.models import Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput
from samples.cli.bounded_team import contract, plan
from samples.cli.bounded_team.contract import WriteContract, check_plan
from samples.cli.bounded_team.agent import BadAnswer
from tests.bounded_team import PretendClaude, commit, git, make_work_copy

GOOD: dict[str, Any] = {
    "requirements": [{"must": "The bug is gone", "proof": "A test\nfor it"}],
    "files": ["src/cli.py", "tests/test_new.py"],
    "not_in_scope": ["Everything else"],
    "suggestions": ["Tidy the names"],
    "questions": [],
}


class Bench:
    """One run's folders, and the stage ready to go."""

    def __init__(self, folder: Path) -> None:
        self.work = make_work_copy(folder)
        self.state = folder / "state"
        self.job = folder / "job.txt"
        self.claude = PretendClaude(folder)
        self.outputs: list[StageOutput] = []

    @property
    def inputs(self) -> dict[str, str]:
        return {"work": str(self.work), "state": str(self.state), "job": str(self.job)}

    def run(self) -> None:
        WriteContract(self.claude.command).act(StageContext(
            runbook_id="bounded-team-plan", run_id="plan-1", resource_id="demo",
            stage=Stage("write-contract"), inputs=self.inputs, fencing_token=1,
            _guard=lambda: None, _record=self.outputs.append))

    @property
    def log(self) -> str:
        return (self.state / "plan-1.log").read_text(encoding="utf-8")

    @property
    def written(self) -> list[str]:
        return sorted(path.name for path in self.state.glob("*contract*"))


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path)


def test_the_contract_holds_the_plan_and_the_facts(bench: Bench) -> None:
    bench.claude.answer(GOOD)
    bench.run()
    data = (bench.state / "plan-1.contract.json").read_bytes()
    saved = json.loads(data)
    assert saved["job"] == "Fix the bug.\nLeave the rest alone."
    assert saved["commit"] == git(bench.work, "rev-parse", "HEAD")
    assert saved["planner"] == "Planner, claude-opus-5-6, high effort"
    assert saved["requirements"] == [
        {"id": 1, "must": "The bug is gone", "proof": "A test for it"}]
    fingerprint = hashlib.sha256(data).hexdigest()
    assert bench.outputs[0].digests == (fingerprint,)

    readable = (bench.state / "plan-1.contract.md").read_text(encoding="utf-8")
    for part in ("> Fix the bug.", "1. The bug is gone", "- src/cli.py",
                 "- Tidy the names", fingerprint):
        assert part in readable
    assert bench.written == ["plan-1.contract.json", "plan-1.contract.md"]


def test_the_planner_gets_the_job_and_may_only_read(bench: Bench) -> None:
    bench.claude.answer(GOOD)
    bench.run()
    assert "Fix the bug.\nLeave the rest alone." in bench.claude.prompts[0]
    options = bench.claude.arguments
    assert options[options.index("--tools") + 1] == "Read,Grep,Glob"
    assert options[options.index("--model") + 1] == "claude-opus-5-6"
    assert "--restricted" in options


def test_a_bad_answer_is_asked_again_with_the_reason(bench: Bench) -> None:
    bench.claude.answer({**GOOD, "files": ["../secret.txt"]})
    bench.claude.answer(GOOD)
    bench.run()
    assert "could not be used: ../secret.txt is outside the repository" in (
        bench.claude.prompts[1])
    assert "plan-1.contract.json" in bench.written


def test_three_bad_answers_stop_the_run(bench: Bench) -> None:
    bench.claude.answer(None)
    bench.claude.fail("error_max_structured_output_retries")
    bench.claude.answer({**GOOD, "requirements": []})
    bench.claude.answer(GOOD)  # must never be reached
    with pytest.raises(PreIssuanceFailure, match="after 3 tries: it has no requirements"):
        bench.run()
    assert len(bench.claude.prompts) == 3
    assert bench.written == []


def test_a_usage_limit_stops_at_once(bench: Bench) -> None:
    bench.claude.fail("success", "You've hit your limit")
    bench.claude.answer(GOOD)
    with pytest.raises(PreIssuanceFailure, match="hit your limit"):
        bench.run()
    assert len(bench.claude.prompts) == 1
    assert "STOPPED: You've hit your limit" in bench.log


def test_an_agent_that_dies_is_reported_with_its_last_words(bench: Bench) -> None:
    with pytest.raises(PreIssuanceFailure, match="without reporting back: no reply left"):
        bench.run()


def test_a_planner_that_hangs_is_stopped(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(contract, "PLANNER", replace(contract.PLANNER, minutes=0.02))
    bench.claude.reply("hang")
    with pytest.raises(PreIssuanceFailure, match="ran past its 0.02 minutes"):
        bench.run()


def test_a_different_model_is_refused(bench: Bench) -> None:
    other = json.dumps({"type": "assistant", "message": {
        "model": "claude-other", "content": [{"type": "text", "text": "hi"}]}})
    bench.claude.answer(GOOD, first=other + "\n")
    with pytest.raises(PreIssuanceFailure, match="but claude-other answered"):
        bench.run()


def test_questions_stop_the_run_and_nothing_is_written(bench: Bench) -> None:
    bench.claude.answer({**GOOD, "requirements": [], "files": [],
                         "questions": ["Which bug?"]})
    with pytest.raises(PreIssuanceFailure, match="needs an answer: Which bug"):
        bench.run()
    assert "needs an answer: Which bug?" in bench.log
    assert bench.written == []


def test_changes_to_the_work_copy_are_caught(bench: Bench) -> None:
    bench.claude.answer(GOOD, first="touch ")
    with pytest.raises(PreIssuanceFailure, match="changed while the Planner"):
        bench.run()
    assert bench.written == []


def test_the_work_copy_is_checked_again_first(bench: Bench) -> None:
    commit(bench.work, "something else")
    with pytest.raises(PreIssuanceFailure, match="not at the latest main"):
        bench.run()
    assert bench.claude.prompts == []


@pytest.mark.parametrize("path", [
    "/etc/passwd", "C:/Windows/x.txt", "..\\x", "a/../../x", ".git/config",
    "sub/.GIT/hooks/x", "src", ".", " ",
])
def test_paths_the_coder_must_not_have_are_refused(bench: Bench, path: str) -> None:
    with pytest.raises(BadAnswer):
        check_plan({**GOOD, "files": [path]}, bench.work)


def test_file_paths_are_tidied(bench: Bench) -> None:
    plan_ = check_plan({**GOOD, "files": ["src\\cli.py", "./src/cli.py"]}, bench.work)
    assert plan_["files"] == ["src/cli.py"]


@pytest.mark.parametrize("change", [
    {"requirements": [{"must": "x"}]}, {"requirements": [{"must": " ", "proof": "y"}]},
    {"requirements": None}, {"files": [3]}, {"files": []}, {"suggestions": [None]},
])
def test_answers_with_holes_are_refused(bench: Bench, change: dict[str, Any]) -> None:
    with pytest.raises(BadAnswer):
        check_plan({**GOOD, **change}, bench.work)


def test_answer_the_question_and_the_same_run_carries_on(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("check-setup", "write-contract"):
        monkeypatch.setattr(plan.runbook.handler(Stage(name)), "_claude",
                            bench.claude.command)
    command = ["run", "--store", "sqlite", "--sqlite-path", str(bench.state / "state.db"),
               "--runbook", "samples.cli.bounded_team.plan:runbook",
               "--run-id", "plan-1", "--resource", "demo"]
    for name, value in bench.inputs.items():
        command += ["--input", f"{name}={value}"]

    bench.claude.answer({**GOOD, "questions": ["Which bug?"]})
    out = io.StringIO()
    assert main(command, environ={}, stdout=out) == 1
    assert "Which bug?" in out.getvalue()

    bench.job.write_text("Fix the bug in cli.py.", encoding="utf-8")
    bench.claude.answer(GOOD)
    assert main(command, environ={}, stdout=io.StringIO()) == 0
    assert "Fix the bug in cli.py." in bench.claude.prompts[1]

    # Once it's written, running again must not ask for a new one.
    assert main(command, environ={}, stdout=io.StringIO()) == 0
    assert len(bench.claude.prompts) == 2
