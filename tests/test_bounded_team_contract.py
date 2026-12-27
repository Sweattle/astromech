"""The bounded team's write-contract stage, with a pretend Planner."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from astromech.models import Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput
from samples.cli.bounded_team import contract
from samples.cli.bounded_team.contract import WriteContract, check_plan
from samples.cli.bounded_team.agent import CLAUDE_CODE, BadAnswer
from samples.cli.bounded_team.roles import CREWS
from tests.bounded_team import PretendClaude, commit, git, make_work_copy

pytestmark = pytest.mark.io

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
    def parameters(self) -> dict[str, str]:
        return {"work": str(self.work), "state": str(self.state), "job": str(self.job),
                "repo": "me/tool", "branch": "main"}

    def run(self) -> None:
        WriteContract(self.claude.command).act(StageContext(
            runbook_id="bounded-team-plan", run_id="plan-1", resource_id="demo",
            stage=Stage("write-contract"), parameters=self.parameters, fencing_token=1,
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
    assert saved["files"] == [
        {"path": "src/cli.py", "new": False, "controls_checks": False},
        {"path": "tests/test_new.py", "new": True, "controls_checks": False}]
    fingerprint = hashlib.sha256(data).hexdigest()
    assert bench.outputs[0].digests == (fingerprint,)

    readable = (bench.state / "plan-1.contract.md").read_text(encoding="utf-8")
    assert saved["publish"] == {
        "repo": "me/tool", "branch": "bounded-team/plan-1", "into": "main"}
    for part in ("> Fix the bug.", "1. The bug is gone", "- src/cli.py (change)\n",
                 "- tests/test_new.py (new file)\n",
                 "- Tidy the names", fingerprint,
                 "- Coder: claude-sonnet-5-6, medium effort, up to 30 minutes and $5 a call",
                 "- In me/tool, from branch bounded-team/plan-1 into main",
                 "- Build stops to ask you at 3 strikes, or once it has spent $15 at list price",
                 "7.5 hours and $42 at list price",
                 "up to $26 more. There is no Round 3"):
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
    assert "--permission-mode" not in options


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
    usual = CREWS[CLAUDE_CODE]
    monkeypatch.setitem(CREWS, CLAUDE_CODE, replace(
        usual, planner=replace(usual.planner, minutes=0.02)))
    bench.claude.reply("hang")
    with pytest.raises(PreIssuanceFailure, match="ran past its 0.02 minutes"):
        bench.run()


def test_a_different_model_is_refused(bench: Bench) -> None:
    other = json.dumps({"type": "assistant", "message": {
        "model": "claude-other", "content": [{"type": "text", "text": "hi"}]}})
    bench.claude.answer(GOOD, first=other + "\n")
    with pytest.raises(PreIssuanceFailure, match="but claude-other answered"):
        bench.run()


def test_an_answer_that_names_no_model_is_refused(bench: Bench) -> None:
    # Claude Code signs its own notices this way. It isn't a model.
    bench.claude.answer(GOOD, model="<synthetic>")
    bench.claude.answer(GOOD)
    with pytest.raises(PreIssuanceFailure, match="nothing shows which model answered"):
        bench.run()
    assert len(bench.claude.prompts) == 1
    assert bench.written == []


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
    # Other names for Git's own files on Windows.
    ".git./config", ".git /config", "GIT~1/config", ".git\u200c/config",
    "src/new.py.",
])
def test_paths_the_coder_must_not_have_are_refused(bench: Bench, path: str) -> None:
    with pytest.raises(BadAnswer):
        check_plan({**GOOD, "files": [path]}, bench.work)


def test_file_paths_are_tidied(bench: Bench) -> None:
    plan_ = check_plan({**GOOD, "files": ["src\\cli.py", "./src/cli.py"]}, bench.work)
    assert [file["path"] for file in plan_["files"]] == ["src/cli.py"]


def test_a_file_git_ignores_is_refused(bench: Bench) -> None:
    (bench.work / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    with pytest.raises(BadAnswer, match="ignored by Git"):
        check_plan({**GOOD, "files": [".venv/Lib/site-packages/pytest.py"]}, bench.work)


def test_if_git_cannot_say_the_run_stops(bench: Bench) -> None:
    (bench.work / ".git").rename(bench.work / "not-git")
    with pytest.raises(PreIssuanceFailure, match="Git could not say"):
        check_plan(GOOD, bench.work)


@pytest.mark.parametrize(("path", "marked"), [
    (".github/workflows/ci.yml", True), ("pyproject.toml", True),
    ("tests/conftest.py", True), ("requirements-dev.txt", True), ("CLAUDE.md", True),
    ("src/cli.py", False), ("tests/test_new.py", False),
])
def test_files_that_affect_the_tests_are_pointed_out(
    bench: Bench, path: str, marked: bool,
) -> None:
    bench.claude.answer({**GOOD, "files": [path]})
    bench.run()
    readable = (bench.state / "plan-1.contract.md").read_text(encoding="utf-8")
    assert ("**Affects how the project is tested**" in readable) is marked


@pytest.mark.parametrize("hidden", ["a\u200bb", "a\u202eb", "a\ufe0fb", "a\u3164b", "a\x1bb"])
def test_invisible_characters_are_refused(bench: Bench, hidden: str) -> None:
    with pytest.raises(BadAnswer, match="invisible characters"):
        check_plan({**GOOD, "suggestions": [hidden]}, bench.work)


def test_markdown_cannot_hide_the_planners_words(bench: Bench) -> None:
    bench.claude.answer({
        **GOOD, "requirements": [{"must": "Fix <!-- a -->", "proof": "%% b %%"}],
        "not_in_scope": ["[c]: d"], "suggestions": ["```e"]})
    bench.run()
    readable = (bench.state / "plan-1.contract.md").read_text(encoding="utf-8")
    for shown in (r"Fix \<!-- a -->", r"\%\% b \%\%", r"- \[c]: d", r"- \`\`\`e"):
        assert shown in readable
    # The Coder's copy keeps the words as they were.
    saved = json.loads((bench.state / "plan-1.contract.json").read_bytes())
    assert saved["requirements"][0]["must"] == "Fix <!-- a -->"


@pytest.mark.parametrize("change", [
    {"requirements": [{"must": "x"}]}, {"requirements": [{"must": " ", "proof": "y"}]},
    {"requirements": None}, {"files": [3]}, {"files": []}, {"suggestions": [None]},
    {"files": "abc"}, {"suggestions": "abc"}, {"requirements": {}},
])
def test_answers_with_holes_are_refused(bench: Bench, change: dict[str, Any]) -> None:
    with pytest.raises(BadAnswer):
        check_plan({**GOOD, **change}, bench.work)
