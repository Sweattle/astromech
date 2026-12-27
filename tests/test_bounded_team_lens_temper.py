"""Lens Temper reviews with temporary input files and pretend providers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Lock
from typing import Any

import pytest

from astromech.models import Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput
from samples.cli.bounded_team import agent, codex, lens_temper, plan, setupcheck
from samples.cli.bounded_team.agent import CLAUDE_CODE, CODEX, Role
from samples.cli.bounded_team.agentlog import KEEP_POSTED
from samples.cli.bounded_team.contract import as_markdown
from samples.cli.bounded_team.lens_temper import LensTemper
from samples.cli.bounded_team.lock import LockContract
from samples.cli.bounded_team.roles import RETRIES, crew, terms
from samples.cli.bounded_team.runlog import Speaker
from tests.test_bounded_team_lock import ANSWER, DONE, WAITING, PlanRun

LENSES = {
    "implementation": Speaker.IMPLEMENTATION_LENS,
    "test-strategy": Speaker.TEST_STRATEGY_LENS,
    "risk": Speaker.RISK_LENS,
}
TEMPLATE = "reviews/reviewer-template.md"
BLANKS = (
    "pass_id", "target_path", "target_revision", "review_input_revision",
    "template_revision", "lens_revision", "feature_request", "intent_card",
    "proposed_plan", "relevant_context", "constraints", "review_lens",
    "previous_adjudications", "cross_cutting_owned",
)
EMPTY: dict[str, Any] = {"findings": [], "questions": []}


def _lens_path(lens: str) -> str:
    return f"reviews/lenses/lens-{lens}.md"


def _manifest_path(lens: str) -> str:
    return f"reviews/manifests/lenses/{lens}.json"


@pytest.fixture
def lens_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "external-lenses"
    template = "Pretend template instructions.\r\n" + "\r\n".join(
        f"{name} = {{{{{name}}}}}" for name in BLANKS)
    files = {TEMPLATE: template}
    for lens in LENSES:
        files[_lens_path(lens)] = f"Words for {lens}.\r\nSecond line."
        files[_manifest_path(lens)] = json.dumps({
            "cross_cutting_ownership": {"primary": [f"ownership for {lens}"]}})
    for relative, content in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
    return folder


class ReviewRun:
    def __init__(self, folder: Path, lens_folder: Path) -> None:
        self.state = folder / "state"
        self.state.mkdir()
        self.work = folder / "work"
        self.work.mkdir()
        self.job = folder / "job.txt"
        self.job.write_text("Use the owner's job file.\n", encoding="utf-8")
        self.parameters = {"work": str(self.work), "state": str(self.state), "branch": "main",
                           "repo": "https://example.com/project", "job": str(self.job),
                           "lens-temper": str(lens_folder)}
        self.outputs: list[StageOutput] = []
        self.written = self.save_contract()

    def file(self, ending: str) -> Path:
        return self.state / f"plan-1.{ending}"

    def save_contract(self, requirement: str = "Fix the bug") -> str:
        contract = {
            **terms("plan-1", self.parameters["repo"], "main",
                    self.parameters.get("models", CLAUDE_CODE)),
            "job": "The owner's request as saved in the contract.", "commit": "abc123",
            "planner": "Planner", "requirements": [{"id": 1, "must": requirement, "proof": "Test"}],
            "files": [{"path": "src/cli.py", "new": False, "controls_checks": False}],
            "not_in_scope": ["Leave release alone"], "suggestions": [], "questions": [],
        }
        data = json.dumps(contract).encode("utf-8")
        fingerprint = hashlib.sha256(data).hexdigest()
        self.file("contract.json").write_bytes(data)
        self.file("contract.md").write_bytes(as_markdown(contract, fingerprint).encode("utf-8"))
        return fingerprint

    def ctx(self, stage: str = "lens-temper") -> StageContext:
        return StageContext(
            runbook_id="bounded-team-plan", run_id="plan-1", resource_id="demo",
            stage=Stage(stage), parameters=self.parameters, fencing_token=1,
            _guard=lambda: None, _record=self.outputs.append,
            _recorded=lambda stage: (self.written,) if stage == "write-contract" else ())

    def approval(self) -> str:
        return LockContract().for_approval(self.ctx("lock-contract"))


@pytest.fixture
def review_run(tmp_path: Path, lens_folder: Path) -> ReviewRun:
    return ReviewRun(tmp_path, lens_folder)


@pytest.mark.parametrize("parameters", [{}, {"lens-temper": ""}, {"lens-temper": " \t"}])
def test_off_needs_no_inputs_and_records_a_skip(parameters: dict[str, str]) -> None:
    outputs: list[StageOutput] = []
    ctx = StageContext("bounded-team-plan", "plan-1", "demo", Stage("lens-temper"), parameters,
                       1, lambda: None, outputs.append)
    LensTemper().act(ctx)
    assert outputs == [StageOutput(nothing_to_do=True)]
    assert lens_temper.setup_problems(parameters) == []


@pytest.mark.parametrize("missing", [
    "", TEMPLATE, *(_lens_path(lens) for lens in LENSES),
    *(_manifest_path(lens) for lens in LENSES),
])
def test_setup_reports_missing_inputs_before_using_the_provider(
    review_run: ReviewRun, lens_folder: Path, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    if missing:
        (lens_folder / missing).unlink()
    else:
        review_run.parameters["lens-temper"] = str(lens_folder / "missing")
    monkeypatch.setattr(setupcheck, "get_ready", lambda *args: [])
    monkeypatch.setattr(setupcheck, "ai_problems", lambda *args: pytest.fail("provider used"))
    with pytest.raises(PreIssuanceFailure) as stopped:
        setupcheck.CheckSetup().act(review_run.ctx("check-setup"))
    message = str(stopped.value)
    assert "Lens Temper" in message
    assert (Path(missing).name if missing else "folder is missing") in message


@pytest.mark.parametrize(
    ("relative", "content", "problem"),
    [(TEMPLATE, "{{ unknown_blank }}", "unknown_blank"),
     (_manifest_path("risk"), '{"cross_cutting_ownership": {"primary": "risk"}}',
      "cross_cutting_ownership.primary")],
)
def test_invalid_review_inputs_stop_before_any_reviewer_starts(
    review_run: ReviewRun, lens_folder: Path, monkeypatch: pytest.MonkeyPatch,
    relative: str, content: str, problem: str,
) -> None:
    (lens_folder / relative).write_text(content, encoding="utf-8")
    monkeypatch.setattr(lens_temper, "ask", lambda *args, **kwargs: pytest.fail("reviewer called"))
    with pytest.raises(PreIssuanceFailure, match=problem):
        LensTemper().act(review_run.ctx())
    assert not review_run.file("lens-temper.json").exists()


@pytest.mark.parametrize("provider,changes", [
    (CLAUDE_CODE, "lens-reviewer=claude-mine:low"), (CODEX, "lens-reviewer=gpt-mine:low")])
def test_reviewers_are_independent_parallel_and_use_the_read_only_planner(
    review_run: ReviewRun, monkeypatch: pytest.MonkeyPatch, provider: str, changes: str,
) -> None:
    review_run.parameters |= {"models": provider, "crew": changes}
    fingerprint = review_run.written = review_run.save_contract()
    contract = review_run.file("contract.json").read_bytes()
    contract_md = review_run.file("contract.md").read_bytes()
    barrier = Barrier(3, timeout=10)
    guard = Lock()
    prompts: dict[Speaker, list[str]] = {}
    completed: list[Speaker] = []
    checks: list[tuple[Path, str]] = []
    severity = dict(zip(LENSES.values(), ("minor", "critical", "major"), strict=True))

    def transport(command: Sequence[str], prompt: str, role: Role, folder: Path,
                  add: Callable[[str], None], environment: Mapping[str, str]) -> str:
        assert role == replace(
            crew(provider, changes).lens_reviewer, speaker=role.speaker, progress=False)
        assert folder == review_run.work
        assert command[command.index("--model") + 1] == role.model
        if provider == CODEX:
            assert command[command.index("--sandbox") + 1] == "read-only"
            assert f"model_reasoning_effort={role.effort}" in command
            assert "--ephemeral" in command and "resume" not in command
        else:
            assert command[command.index("--tools") + 1] == "Read,Grep,Glob"
            assert command[command.index("--effort") + 1] == role.effort
            assert command[command.index("--max-budget-usd") + 1] == str(role.dollars)
            assert "--no-session-persistence" in command
        with guard:
            attempts = prompts.setdefault(role.speaker, [])
            attempts.append(prompt)
            first = len(attempts) == 1
        if first:
            barrier.wait()

        level = severity[role.speaker]
        answer: dict[str, Any] = {
            "findings": [{"severity": level, "problem": f"{level} problem",
                          "smallest_fix": f"{level} fix"}],
            "questions": ["Ask the owner"] if level == "major" else [],
        }
        if level == "minor" and first:
            answer["findings"][0]["severity"] = "impossible"
        checking = "CHECKING: the requirements"
        if provider == CODEX:
            for text in (checking, json.dumps(answer)):
                add(json.dumps({"type": "item.completed", "item": {
                    "type": "agent_message", "text": text}}))
            add(json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 10, "cached_input_tokens": 3, "output_tokens": 2}}))
        else:
            add(json.dumps({"type": "assistant", "message": {
                "model": role.model, "content": [{"type": "text", "text": checking}]}}))
            add(json.dumps({"type": "result", "structured_output": answer, "usage": {
                "input_tokens": 7, "cache_read_input_tokens": 3, "output_tokens": 2}}))
        with guard:
            completed.append(role.speaker)
        return ""

    def check_git(work: Path, branch: str) -> list[str]:
        assert len(completed) == 4
        checks.append((work, branch))
        return []

    monkeypatch.setattr(agent, "run_agent", transport)
    monkeypatch.setattr(codex, "run_agent", transport)
    monkeypatch.setattr(codex, "find", lambda: ("pretend-codex",))
    monkeypatch.setattr(setupcheck, "git_problems", check_git)
    LensTemper().act(review_run.ctx())
    assert checks == [(review_run.work, "main")]
    assert review_run.file("contract.json").read_bytes() == contract
    assert review_run.file("contract.md").read_bytes() == contract_md
    assert not review_run.file("locked.json").exists()
    assert review_run.outputs == [StageOutput(text="Lens Temper reviews complete")]
    assert len(prompts[Speaker.IMPLEMENTATION_LENS]) == 2
    logged = review_run.file("log").read_text(encoding="utf-8")
    for lens, speaker in LENSES.items():
        prompt, *retries = prompts[speaker]
        assert all(retry == prompt for retry in retries)
        assert prompt.startswith("Pretend template instructions.\n")
        assert "\r" not in prompt and KEEP_POSTED not in prompt
        for name in BLANKS:
            assert f"{name} =" in prompt and "{{" + name + "}}" not in prompt
        for value in ("plan-1-lens-temper", "plan-1.contract.md", fingerprint, "abc123",
                      "The owner's request as saved", "Fix the bug", "Leave release alone",
                      "Words for " + lens + ".\nSecond line.", "ownership for " + lens,
                      "Answer format"):
            assert value in prompt
        for other in LENSES.keys() - {lens}:
            assert f"Words for {other}" not in prompt and f"ownership for {other}" not in prompt
        assert all(f"{level} problem" not in prompt for level in severity.values())
        assert any("CHECKING: the requirements" in line and f'component="{speaker.value}"' in line
                   for line in logged.splitlines())

    usage = json.loads(review_run.file("usage.json").read_bytes())
    assert usage == {"agents": {"Lens Temper": 36}, "read": 40, "cached": 12, "limit": None}
    approval = review_run.approval()
    assert f"By {crew(provider, changes).lens_reviewer.model}." in approval
    ordered = ["Critical (test-strategy)", "Major (risk)", "Minor (implementation)",
               "Questions for you", "Ask the owner", "# Contract"]
    positions = [approval.index(text) for text in ordered]
    assert positions == sorted(positions)
    assert "major problem\n  Smallest fix: major fix" in approval
    changed = review_run.save_contract("A changed requirement")
    with pytest.raises(PreIssuanceFailure, match="have changed since"):
        review_run.approval()
    review_run.written = changed  # even for a contract that may be locked, an old review won't do
    stale = review_run.approval()
    assert "The contract changed after review" in stale
    assert "A changed requirement" in stale and "major fix" not in stale


@pytest.mark.parametrize("bad", [
    {},
    {"findings": "none", "questions": []},
    {"findings": [{"severity": "major", "problem": "problem", "smallest_fix": " "}],
     "questions": []},
    {"findings": [], "questions": [42]},
])
def test_exhausted_retries_identify_the_reviewer_and_prevent_approval(
    review_run: ReviewRun, monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any],
) -> None:
    attempts: list[Speaker] = []

    def answer(role: Role, *args: Any, **kwargs: Any) -> dict[str, Any]:
        attempts.append(role.speaker)
        return bad if role.speaker == Speaker.RISK_LENS else EMPTY

    monkeypatch.setattr(lens_temper, "ask", answer)
    monkeypatch.setattr(setupcheck, "git_problems", lambda *args: [])
    with pytest.raises(PreIssuanceFailure, match="Risk Reviewer gave no usable answer"):
        LensTemper().act(review_run.ctx())
    assert attempts.count(Speaker.RISK_LENS) == RETRIES + 1
    assert not review_run.outputs and not review_run.file("lens-temper.json").exists()


@pytest.mark.parametrize("failed", [(), (Speaker.IMPLEMENTATION_LENS, Speaker.RISK_LENS)])
def test_git_problems_stop_the_run_after_all_reviews(
    review_run: ReviewRun, monkeypatch: pytest.MonkeyPatch, failed: tuple[Speaker, ...],
) -> None:
    completed: list[Speaker] = []
    checks: list[tuple[Path, str]] = []

    def answer(role: Role, *args: Any, **kwargs: Any) -> dict[str, Any]:
        completed.append(role.speaker)
        return {} if role.speaker in failed else EMPTY

    def check_git(work: Path, branch: str) -> list[str]:
        assert set(completed) == set(LENSES.values())
        checks.append((work, branch))
        return ["the work copy has changes that aren't committed"]

    monkeypatch.setattr(lens_temper, "ask", answer)
    monkeypatch.setattr(setupcheck, "git_problems", check_git)
    with pytest.raises(PreIssuanceFailure, match="changes that aren't committed") as stopped:
        LensTemper().act(review_run.ctx())
    for speaker in failed:
        assert f"{speaker.value} gave no usable answer" in str(stopped.value)
        assert completed.count(speaker) == RETRIES + 1
    assert checks == [(review_run.work, "main")]
    assert not review_run.outputs and not review_run.file("lens-temper.json").exists()


@pytest.mark.io
def test_plan_shows_questions_even_without_findings_and_leaves_the_owner_to_approve(
    tmp_path: Path, lens_folder: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = PlanRun(tmp_path)
    started._parameters["lens-temper"] = lens_folder
    for name in ("check-setup", "write-contract"):
        monkeypatch.setattr(plan.runbook.handler(Stage(name)), "_claude", started.claude.command)

    def answer(role: Role, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {**EMPTY, "questions": ["Which release?"] if role.speaker == Speaker.RISK_LENS else []}

    monkeypatch.setattr(lens_temper, "ask", answer)
    started.claude.answer(ANSWER)
    assert started.run() == WAITING, started.printed
    assert not started.file("locked.json").exists()
    approval = started.for_approval()["text"]
    assert approval is not None
    assert approval.index("No findings.") < approval.index("Which release?") < approval.index(
        "# Contract")
    assert started.approve() == DONE
    assert started.run() == DONE
    assert started.file("locked.json").read_bytes() == started.file("contract.json").read_bytes()
