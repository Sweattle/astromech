"""What each Build stage decides. Git is a table of files, and the agents' answers are canned."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

import pytest

from astromech.models import Stage
from astromech.operations import PreIssuanceFailure, ProviderTerminalFailure
from astromech.runner import StageContext, StageHandler, StageOutput
from samples.cli.bounded_team import attempt as stages
from samples.cli.bounded_team import job, verdict
from samples.cli.bounded_team.agent import CLAUDE_CODE, CODEX, GROK, BadAnswer, Role
from samples.cli.bounded_team.attempt import (
    Accept, AgreedFiles, Build, Code, Review, SecondRound, Start,
)
from samples.cli.bounded_team.job import NOT_NEEDED
from samples.cli.bounded_team.record import Attempt, Record, Verdict, load_record
from samples.cli.bounded_team.roles import SPLICE, terms
from samples.cli.bounded_team.runlog import Speaker

Files = dict[str, str]

SENT_BACK = StageOutput(sent_back=True)
ENFORCER, REVIEWER, ASTROMECH = Speaker.ENFORCER, Speaker.CODE_REVIEWER, Speaker.ASTROMECH
NOTHING = "The Coder changed nothing"

BASE: Files = {"src/cli.py": "x = 1", "README.md": "Read me"}
FIRST: Files = {**BASE, "src/cli.py": "x = 2"}
SECOND: Files = {**BASE, "src/cli.py": "x = 3"}
STRAY: Files = {**FIRST, "README.md": "Changed", "stray.py": "pass"}

DONE = {"summary": "Set x", "conflict": ""}
PASS: dict[str, Any] = {"verdict": "PASS", "findings": [], "notes": []}
REJECT: dict[str, Any] = {
    "verdict": "REJECT", "notes": [],
    "findings": [{"where": "src/cli.py line 1", "problem": "It should be 3", "earlier": 0}]}
FOUND = "src/cli.py line 1: It should be 3"
MET = {"requirements": [
    {"id": 1, "met": True, "file": "src/cli.py", "line": 1, "why": "x is set here"}]}


def tree(files: Files) -> str:
    """The same files always have the same fingerprint."""
    return json.dumps(files, sort_keys=True)


class PretendGit:
    """The work copy: the files in it now, and the commit it is at."""

    def __init__(self) -> None:
        self.files = dict(BASE)
        self.ignored: list[str] = []
        self.head = self.server = "commit-1"
        self.not_ready: list[str] = []
        self.no_ai: list[str] = []
        self.asked_about: dict[str, list[str]] = {}
        self.begun_at = ""

    def tree_id(self, work: Path) -> str:
        return tree(self.files)

    def tree_of(self, work: Path, commit: str) -> str:
        return tree(BASE)

    def changed_files(self, work: Path, old: str, new: str) -> list[str]:
        before, after = json.loads(old), json.loads(new)
        return [path for path in {**before, **after} if before.get(path) != after.get(path)]

    def ignored_files(self, work: Path) -> list[str]:
        return self.ignored

    def difference(self, work: Path, old: str, new: str) -> str:
        after = json.loads(new)
        return "\n".join(f"{path}: {after.get(path)}"
                         for path in self.changed_files(work, old, new))

    def line_count(self, work: Path, where: str, path: str) -> int | None:
        files = json.loads(where)
        return len(files[path].splitlines()) if path in files else None

    def put_back(self, work: Path, paths: Iterable[str], where: str) -> None:
        old = json.loads(where)
        for path in paths:
            self.files.pop(path, None)
            if path in old:
                self.files[path] = old[path]
        self.ignored = [path for path in self.ignored if path not in paths]

    def bring_back(self, work: Path, commit: str, where: str, now: str) -> bool:
        if now == where or now != tree(BASE):
            return False
        self.files = json.loads(where)
        return True

    def head_commit(self, work: Path) -> str:
        return self.head

    def on_server(self, work: Path, branch: str) -> str:
        return self.server

    def get_ready(self, *_: object) -> list[str]:
        return self.not_ready

    def team_problems(self, wanted: dict[str, list[str]], *_: object) -> list[str]:
        self.asked_about = wanted
        return self.no_ai

    def begin_work(self, work: Path, commit: str) -> None:
        self.begun_at = commit


class Bench:
    """One Build run's folders, with a locked contract, and the stages ready to go."""

    def __init__(self, folder: Path) -> None:
        self.git = PretendGit()
        self.work, self.state = folder / "work", folder / "state"
        self.state.mkdir()
        self.prompts: list[str] = []
        self.outputs: list[StageOutput] = []
        self._answers: list[tuple[dict[str, Any], Callable[[], None]]] = []
        self.lock(self.state / "plan-1.locked.json")
        self.record = Record(self.fingerprint)

    def lock(self, path: Path, models: str = CLAUDE_CODE, crew: str = "", **limits: int) -> None:
        contract = {
            "job": "Set x", "commit": "commit-1", "not_in_scope": [],
            "requirements": [{"id": 1, "must": "x is set", "proof": "A test"}],
            "files": [{"path": "src/cli.py"}, {"path": "tests/test_new.py"}],
            **terms("plan-1", "https://example.com/me/tool", "main", models, crew)}
        contract["limits"] |= limits
        data = json.dumps(contract).encode()
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        self.contract, self.fingerprint = path, hashlib.sha256(data).hexdigest()

    @property
    def context(self) -> StageContext:
        return StageContext(
            runbook_id="bounded-team-build", run_id="build-1", resource_id="demo",
            stage=Stage("any"), fencing_token=1, _guard=lambda: None,
            _record=self.outputs.append, parameters={
                "work": str(self.work), "state": str(self.state),
                "contract": str(self.contract), "fingerprint": self.fingerprint})

    @property
    def path(self) -> Path:
        return self.state / "build-1.build.json"

    @property
    def build(self) -> Build:
        self.record.save(self.path)
        return Build(self.context)

    @property
    def log(self) -> str:
        return (self.state / "build-1.log").read_text(encoding="utf-8")

    def handed_in(self, files: Files, *verdicts: Verdict) -> Attempt:
        """An attempt that was made before the stage under test."""
        attempt = Attempt(tree(files), list(verdicts), len(self.record.attempts) + 1)
        self.record.attempts.append(attempt)
        self.git.files = dict(files)
        return attempt

    def three_strikes(self) -> None:
        self.handed_in(FIRST, no(ENFORCER, FIRST, "Old problem"))
        for files in (SECOND, FIRST, SECOND):
            self.handed_in(files, no(ENFORCER, files, "Still wrong"))

    def will_answer(self, answer: dict[str, Any], files: Files | None = None,
                    head: str = "commit-1") -> None:
        """The next agent's answer, and what it leaves in the work copy."""
        def leave() -> None:
            self.git.files = self.git.files if files is None else dict(files)
            self.git.head = head

        self._answers.append((answer, leave))

    def ask(self, role: Role, prompt: str, answer_format: object, **_: object) -> dict[str, Any]:
        if not self._answers:
            pytest.fail(f"the {role.speaker.value} should not have been asked")
        self.prompts.append(prompt)
        answer, leave = self._answers.pop(0)
        leave()
        return answer

    def run(self, stage: StageHandler) -> StageOutput | None:
        """Run the stage, and return what it said about itself, if anything."""
        self.outputs.clear()
        self.record.save(self.path)
        stage.act(self.context)
        self.record = load_record(self.path)
        return self.outputs[-1] if self.outputs else None


def yes(by: Speaker, files: Files, *met: str) -> Verdict:
    return Verdict(by.value, True, tree(files), met=met)


def no(by: Speaker, files: Files, *findings: str) -> Verdict:
    return Verdict(by.value, False, tree(files), findings)


def all_pass(files: Files) -> tuple[Verdict, ...]:
    return yes(ASTROMECH, files), yes(ENFORCER, files, "1. here"), yes(REVIEWER, files)


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    bench = Bench(tmp_path)
    for module, names in (
        (stages, ("begin_work", "difference", "ignored_files", "put_back", "tree_id", "tree_of",
                  "get_ready", "head_commit", "on_server", "team_problems")),
        (job, ("bring_back", "changed_files", "ignored_files", "tree_id")),
        (verdict, ("line_count",)),
    ):
        for name in names:
            monkeypatch.setattr(module, name, getattr(bench.git, name))
    monkeypatch.setattr(job, "ask", bench.ask)
    return bench


# Start

def test_asking_what_stops_the_ai_does_not_count_as_looking(bench: Bench) -> None:
    assert bench.build.ai_problems(()) == []
    assert bench.path not in stages._ready
    bench.run(Start())
    assert bench.path in stages._ready


def test_each_ai_of_a_mixed_team_is_asked_about_its_own_models(bench: Bench) -> None:
    bench.lock(bench.contract, SPLICE, "coder=Codex/sol, enforcer=Grok/grok, release-manager=Codex/luna")
    bench.record = Record(bench.fingerprint)
    bench.build.ai_problems(())
    assert bench.git.asked_about == {
        CODEX: ["sol", "luna"], GROK: ["grok"], CLAUDE_CODE: ["claude-opus-5-6"]}


def test_start_begins_work_when_everything_is_ready(bench: Bench) -> None:
    Start().act(bench.context)
    assert bench.git.begun_at == "commit-1"
    assert load_record(bench.path) == Record(bench.fingerprint)


def _moved_here(bench: Bench) -> None:
    bench.git.head = "commit-2"


def _moved_on_server(bench: Bench) -> None:
    bench.git.server = "commit-2"


def _server_down(bench: Bench) -> None:
    bench.git.server = ""


def _other_strikes(bench: Bench) -> None:
    bench.lock(bench.contract, strikes=9)


def _other_rounds(bench: Bench) -> None:
    bench.lock(bench.contract, rounds=3)


def _contract_in_reach(bench: Bench) -> None:
    bench.lock(bench.work / "plan-1.locked.json")


def _hidden_file(bench: Bench) -> None:
    bench.git.ignored = ["secret.env"]


@pytest.mark.parametrize(("spoil", "problem"), [
    (_moved_here, "main has moved since the contract was written"),
    (_moved_on_server, "main has moved since the contract was written"),
    (_server_down, "^could not find main on the server: check the network$"),
    (_other_strikes, "does not allow 2 rounds of 3 strikes"),
    (_other_rounds, "does not allow 2 rounds of 3 strikes"),
    (_contract_in_reach, "inside the work copy"),
    (_hidden_file, "1 files that Git ignores, such as secret.env"),
])
def test_start_refuses(bench: Bench, spoil: Callable[[Bench], None], problem: str) -> None:
    spoil(bench)
    with pytest.raises(PreIssuanceFailure, match=problem):
        Start().act(bench.context)
    assert not bench.git.begun_at


def test_start_lists_every_problem_at_once(bench: Bench) -> None:
    bench.git.not_ready, bench.git.no_ai = ["No Git identity"], ["Claude is signed out"]
    bench.git.server = "commit-2"
    with pytest.raises(PreIssuanceFailure,
                       match="No Git identity; Claude is signed out; main has moved"):
        Start().act(bench.context)


# Code

def test_the_coder_hands_in_what_it_changed(bench: Bench) -> None:
    bench.will_answer(DONE, FIRST)
    assert bench.run(Code(1, 0)) is None
    assert bench.record.attempts == [Attempt(tree(FIRST), number=1)]
    assert "An earlier attempt was rejected" not in bench.prompts[0]


def test_a_first_coder_that_changes_nothing_is_rejected(bench: Bench) -> None:
    bench.will_answer(DONE)
    assert bench.run(Code(1, 0)) == SENT_BACK
    assert bench.record.attempts[0].rejection == no(ASTROMECH, BASE, NOTHING)


def test_a_coder_that_leaves_a_rejection_as_it_was_has_the_same_problem_again(
        bench: Bench) -> None:
    bench.handed_in(FIRST, yes(ASTROMECH, FIRST), no(ENFORCER, FIRST, "Wrong"))
    bench.will_answer(DONE)
    assert bench.run(Code(2, 0)) == SENT_BACK
    rejection = bench.record.attempts[1].rejection
    assert rejection and rejection.findings == (NOTHING,) and rejection.again


def test_the_coder_is_not_needed_once_the_code_is_accepted(bench: Bench) -> None:
    bench.handed_in(FIRST, *all_pass(FIRST))
    assert bench.run(Code(2, 0)) == NOT_NEEDED
    assert len(bench.record.attempts) == 1


def test_the_coder_is_not_needed_once_the_round_has_spent_its_dollars(bench: Bench) -> None:
    bench.handed_in(FIRST, no(ENFORCER, FIRST, "Wrong"))
    bench.record.dollars = 15
    assert bench.run(Code(2, 0)) == NOT_NEEDED


@pytest.mark.parametrize("stage", [Code(5, 1), Code(5, 2)])
def test_a_coder_is_not_needed_at_another_number_of_strikes(bench: Bench, stage: Code) -> None:
    bench.handed_in(FIRST, no(ENFORCER, FIRST, "Wrong"))  # a free first look: no strikes
    assert bench.run(stage) == NOT_NEEDED


def test_a_retry_puts_back_files_outside_the_contract(bench: Bench) -> None:
    bench.handed_in(STRAY, no(ASTROMECH, STRAY, "stray.py: not agreed"))
    bench.git.ignored = ["hidden.log"]
    bench.will_answer(DONE)
    assert bench.run(Code(2, 0)) is None
    assert bench.git.files == FIRST
    assert bench.git.ignored == []
    assert bench.record.attempts[1].tree == tree(FIRST)
    assert "stray.py: pass" not in bench.prompts[0]


def test_a_retry_is_told_what_is_wrong_and_what_not_to_bring_back(bench: Bench) -> None:
    bench.handed_in(FIRST, no(ENFORCER, FIRST, "Old problem"))
    bench.handed_in(SECOND, no(ENFORCER, SECOND, "New problem"))
    bench.will_answer(DONE, FIRST)
    bench.run(Code(3, 1))
    to_fix, fixed = bench.prompts[0].split("Found and fixed before.")
    assert "What the Enforcer said must be put right:" in to_fix
    assert "New problem" in to_fix and "Old problem" not in to_fix
    assert "Old problem" in fixed and "New problem" not in fixed
    assert "src/cli.py: x = 3" in to_fix


def test_a_retry_starts_from_this_jobs_code_after_another_job(bench: Bench) -> None:
    bench.handed_in(FIRST, no(ENFORCER, FIRST, "Wrong"))
    bench.git.files = dict(BASE)
    bench.will_answer(DONE)
    bench.run(Code(2, 0))
    assert bench.git.files == FIRST


def test_a_coder_that_was_already_written_down_is_not_asked_again(bench: Bench) -> None:
    bench.handed_in(FIRST)
    assert bench.run(Code(1, 0)) is None
    assert len(bench.record.attempts) == 1


def test_a_run_cut_off_after_an_empty_attempt_still_shows_it_was_sent_back(bench: Bench) -> None:
    bench.handed_in(BASE, no(ASTROMECH, BASE, NOTHING))
    assert bench.run(Code(1, 0)) == SENT_BACK


def test_a_coder_that_says_the_contract_cannot_be_met_ends_the_run(bench: Bench) -> None:
    bench.will_answer({"summary": "Nothing", "conflict": "x is\nread only"})
    with pytest.raises(ProviderTerminalFailure, match="can't be met: x is read only"):
        bench.run(Code(1, 0))


def test_a_coder_that_moves_the_work_copy_to_another_commit_ends_the_run(bench: Bench) -> None:
    bench.will_answer(DONE, FIRST, head="commit-2")
    with pytest.raises(ProviderTerminalFailure, match="moved to another commit"):
        bench.run(Code(1, 0))
    assert load_record(bench.path).attempts == []


@pytest.mark.parametrize("bad", [
    {"summary": "Set x"}, {"summary": " ", "conflict": ""}, {"summary": "Set x", "conflict": None},
])
def test_a_coders_answer_with_a_part_missing_is_a_bad_answer(bad: dict[str, Any]) -> None:
    with pytest.raises(BadAnswer):
        stages._check_coder(bad)


def test_a_blank_conflict_is_no_conflict() -> None:
    assert stages._check_coder({"summary": "Set x", "conflict": " \n"}) == ("Set x", "")


# AgreedFiles

def test_a_change_to_agreed_files_only_passes(bench: Bench) -> None:
    bench.handed_in({**FIRST, "tests/test_new.py": "pass"})
    assert bench.run(AgreedFiles(1)) is None
    assert bench.record.attempts[0].passed(ASTROMECH)


def test_every_file_outside_the_contract_is_named(bench: Bench) -> None:
    bench.handed_in(STRAY)
    bench.git.ignored = ["hidden.log"]
    assert bench.run(AgreedFiles(1)) == SENT_BACK
    rejection = bench.record.attempts[0].rejection
    assert rejection and not rejection.again
    assert rejection.findings == tuple(
        f"{path}: not a file the contract lets you change"
        for path in ("README.md", "hidden.log", "stray.py"))


def test_the_same_file_outside_the_contract_twice_is_the_same_problem(bench: Bench) -> None:
    bench.handed_in(STRAY)
    bench.run(AgreedFiles(1))
    bench.handed_in({**STRAY, "src/cli.py": "x = 3"})
    bench.run(AgreedFiles(2))
    rejection = bench.record.attempts[1].rejection
    assert rejection and rejection.again


def test_the_file_check_stops_if_the_code_is_not_what_was_handed_in(bench: Bench) -> None:
    bench.handed_in(FIRST)
    bench.git.files = dict(SECOND)
    with pytest.raises(PreIssuanceFailure, match="not what the Coder handed in: src/cli.py"):
        bench.run(AgreedFiles(1))
    assert load_record(bench.path).attempts[0].verdicts == []


def test_the_file_check_is_not_needed_without_a_change(bench: Bench) -> None:
    assert bench.run(AgreedFiles(1)) == NOT_NEEDED
    bench.handed_in(BASE, no(ASTROMECH, BASE, NOTHING))
    assert bench.run(AgreedFiles(1)) == NOT_NEEDED


@pytest.mark.parametrize(("said", "shows"), [
    (yes(ASTROMECH, FIRST), None), (no(ASTROMECH, FIRST, "stray.py"), SENT_BACK)])
def test_a_file_check_that_was_already_written_down_is_kept(
        bench: Bench, said: Verdict, shows: StageOutput | None) -> None:
    bench.handed_in(FIRST, said)
    assert bench.run(AgreedFiles(1)) == shows
    assert bench.record.attempts[0].verdicts == [said]


# Review

def test_the_enforcers_pass_says_where_each_requirement_is_met(bench: Bench) -> None:
    bench.handed_in(FIRST, yes(ASTROMECH, FIRST))
    bench.will_answer({**PASS, **MET})
    assert bench.run(Review(1, ENFORCER)) is None
    assert bench.record.enforced == yes(ENFORCER, FIRST, "1. src/cli.py line 1: x is set here")


def test_a_reviewer_that_finds_a_bug_sends_the_code_back(bench: Bench) -> None:
    bench.handed_in(FIRST, yes(ASTROMECH, FIRST), yes(ENFORCER, FIRST))
    bench.will_answer(REJECT)
    assert bench.run(Review(1, REVIEWER)) == SENT_BACK
    assert bench.record.attempts[0].rejection == no(REVIEWER, FIRST, FOUND)


@pytest.mark.parametrize("judge", [ENFORCER, REVIEWER])
def test_nobody_reviews_code_that_was_already_sent_back(bench: Bench, judge: Speaker) -> None:
    bench.handed_in(STRAY, no(ASTROMECH, STRAY, "stray.py"))
    assert bench.run(Review(1, judge)) == NOT_NEEDED


@pytest.mark.parametrize("judge", [ENFORCER, REVIEWER])
def test_a_review_with_no_attempt_is_not_needed(bench: Bench, judge: Speaker) -> None:
    assert bench.run(Review(1, judge)) == NOT_NEEDED


def test_the_enforcer_is_finished_once_it_has_passed_the_code(bench: Bench) -> None:
    bench.handed_in(FIRST, yes(ENFORCER, FIRST), no(REVIEWER, FIRST, "A bug"))
    bench.handed_in(SECOND, yes(ASTROMECH, SECOND))
    assert bench.run(Review(2, ENFORCER)) == NOT_NEEDED


def test_the_code_reviewer_checks_that_a_fix_kept_what_the_enforcer_passed(bench: Bench) -> None:
    bench.handed_in(FIRST, yes(ENFORCER, FIRST, "1. where it was"), no(REVIEWER, FIRST, "A bug"))
    bench.handed_in(SECOND, yes(ASTROMECH, SECOND))
    bench.will_answer({**PASS, **MET})
    bench.run(Review(2, REVIEWER))
    assert "1. where it was" in bench.prompts[0] and "1. A bug" in bench.prompts[0]
    passed = bench.record.attempts[1].passed(REVIEWER)
    assert passed and passed.met == ("1. src/cli.py line 1: x is set here",)
    assert bench.record.accepted


@pytest.mark.parametrize("judge", [ENFORCER, REVIEWER])
def test_a_verdict_is_refused_if_the_code_changed_meanwhile(bench: Bench, judge: Speaker) -> None:
    enforced = [] if judge is ENFORCER else [yes(ENFORCER, FIRST)]
    bench.handed_in(FIRST, *enforced)
    bench.will_answer({**PASS, **MET}, SECOND)
    with pytest.raises(PreIssuanceFailure, match="not what the Coder handed in"):
        bench.run(Review(1, judge))
    assert load_record(bench.path).attempts[0].verdicts == enforced


def test_code_that_is_not_what_was_handed_in_is_not_reviewed(bench: Bench) -> None:
    bench.handed_in(FIRST)
    bench.git.files = dict(SECOND)
    with pytest.raises(PreIssuanceFailure, match="not what the Coder handed in"):
        bench.run(Review(1, ENFORCER))
    assert bench.prompts == []


def test_a_reviewer_that_says_the_contract_cannot_be_met_ends_the_run(bench: Bench) -> None:
    bench.handed_in(FIRST, yes(ENFORCER, FIRST))
    bench.will_answer({**REJECT, "verdict": "SPECIFICATION_CONFLICT"})
    with pytest.raises(ProviderTerminalFailure, match=f"Code Reviewer says .* met: {FOUND}"):
        bench.run(Review(1, REVIEWER))


@pytest.mark.parametrize(("said", "shows"), [
    (yes(ENFORCER, FIRST), None), (no(ENFORCER, FIRST, "Wrong"), SENT_BACK)])
def test_a_verdict_that_was_already_written_down_is_not_asked_for_again(
        bench: Bench, said: Verdict, shows: StageOutput | None) -> None:
    bench.handed_in(FIRST, said)
    assert bench.run(Review(1, ENFORCER)) == shows
    assert bench.record.attempts[0].verdicts == [said]


# SecondRound

def test_the_owner_is_asked_only_when_the_round_is_stuck(bench: Bench) -> None:
    bench.handed_in(FIRST, no(ENFORCER, FIRST, "Wrong"))
    bench.record.save(bench.path)
    assert not SecondRound().approval_needed(bench.context)
    bench.three_strikes()
    bench.record.save(bench.path)
    assert SecondRound().approval_needed(bench.context)


def test_the_owner_sees_what_is_wrong_and_what_a_yes_costs(bench: Bench) -> None:
    bench.three_strikes()
    bench.record.dollars = 7.5
    bench.record.save(bench.path)
    asked = SecondRound().for_approval(bench.context)
    for part in ("Round 1 is over: 3 strikes", "- Enforcer: Still wrong",
                 "- Attempt 4: Enforcer sent it back", "Spent so far: $7.50",
                 "3 more strikes, and up to $26 more. There is no Round 3."):
        assert part in asked
    assert "Old problem" not in asked


def test_with_codex_the_owner_sees_tokens_and_no_dollars(bench: Bench) -> None:
    bench.lock(bench.contract, CODEX)
    bench.record = Record(bench.fingerprint, tokens=1_500_000)
    bench.handed_in(FIRST, no(ENFORCER, FIRST, "Wrong"))
    bench.record.save(bench.path)
    asked = SecondRound().for_approval(bench.context)
    assert "Used so far: 1,500,000 tokens." in asked and "$" not in asked


def test_with_a_mixed_team_the_owner_sees_both_and_what_a_yes_may_add(bench: Bench) -> None:
    bench.lock(bench.contract, SPLICE, "enforcer=Codex/gpt-6.2-sol")
    bench.record = Record(bench.fingerprint, dollars=15.5, tokens=30_000)
    bench.record.save(bench.path)
    asked = SecondRound().for_approval(bench.context)
    assert ("Spent so far: $15.50 at list price for Claude Code's part.\n"
            "Used so far: 30,000 tokens for the others'.") in asked
    assert "3 more strikes, and up to $23 more for Claude Code's part." in asked


def test_with_a_mixed_team_no_dollars_are_promised_if_claude_builds_nothing(bench: Bench) -> None:
    bench.lock(bench.contract, SPLICE, "coder=Codex/a, enforcer=Codex/a, code-reviewer=Codex/a")
    bench.record = Record(bench.fingerprint, tokens=1_500_000)
    bench.record.save(bench.path)
    assert "3 more strikes. There is no Round 3." in SecondRound().for_approval(bench.context)


def test_a_yes_starts_round_two_with_fresh_limits(bench: Bench) -> None:
    bench.three_strikes()
    bench.record.dollars = 15
    bench.run(SecondRound())
    build = bench.build
    assert build.round == 2
    assert build.stuck() is None
    assert build.limit_used() == 0


def test_running_the_second_round_stage_again_does_not_start_it_afresh(bench: Bench) -> None:
    bench.three_strikes()
    bench.run(SecondRound())
    bench.handed_in(FIRST, no(ENFORCER, FIRST, "Wrong"))
    bench.record.dollars = 5
    bench.run(SecondRound())
    assert (bench.record.round_two, bench.record.round_two_from) == (4, 0)


# Accept

def test_accept_records_exactly_the_code_that_was_passed(bench: Bench) -> None:
    bench.handed_in(FIRST, *all_pass(FIRST))
    done = bench.run(Accept())
    assert done and done.digests == (tree(FIRST), bench.fingerprint)
    assert done.text == "accepted on attempt 1"


def test_accept_gives_up_when_nothing_was_accepted(bench: Bench) -> None:
    bench.three_strikes()
    bench.record.round_two = 1
    with pytest.raises(ProviderTerminalFailure,
                       match="Round 2 is over: 3 strikes.*Still wrong: Still wrong"):
        bench.run(Accept())


def test_accepted_code_that_has_since_changed_is_refused(bench: Bench) -> None:
    bench.handed_in(FIRST, *all_pass(FIRST))
    bench.git.files = dict(SECOND)
    with pytest.raises(PreIssuanceFailure, match="not what the Coder handed in: src/cli.py"):
        bench.run(Accept())


def test_accept_gets_the_code_back_after_another_job(bench: Bench) -> None:
    bench.handed_in(FIRST, *all_pass(FIRST))
    bench.git.files = dict(BASE)
    bench.run(Accept())
    assert bench.git.files == FIRST


# Build's helpers

def test_a_run_cannot_carry_on_with_another_contract(bench: Bench) -> None:
    bench.record.contract = "another"
    with pytest.raises(ProviderTerminalFailure, match="began with a different contract"):
        _ = bench.build


def test_a_file_git_ignores_means_the_code_is_not_the_same(bench: Bench) -> None:
    attempt = bench.handed_in(FIRST)
    bench.build.same_code(attempt)
    bench.git.ignored = ["hidden.log"]
    with pytest.raises(PreIssuanceFailure, match="hidden.log"):
        bench.build.same_code(attempt)


def test_the_log_tells_a_free_first_look_from_a_strike(bench: Bench) -> None:
    bench.handed_in(FIRST)
    build = bench.build
    build.judge(bench.context, build.record.attempts[0], ENFORCER, ["Wrong"])
    assert "First look, so it isn't a strike" in bench.log and "Strike 1" not in bench.log
    build.judge(bench.context, build.record.attempts[0], ENFORCER, ["Wrong"])
    assert "Strike 1 of 3" in bench.log


@pytest.mark.parametrize(("round_two", "says"), [(None, True), (1, False)])
def test_the_third_strike_ends_round_one_and_accept_ends_round_two(
        bench: Bench, round_two: int | None, says: bool) -> None:
    bench.three_strikes()
    bench.record.round_two = round_two
    bench.record.attempts[-1].verdicts.clear()
    build = bench.build
    build.judge(bench.context, build.record.attempts[-1], ENFORCER, ["Still wrong"])
    assert "Strike 3 of 3" in bench.log
    assert ("is over: 3 strikes" in bench.log) is says


def test_notes_do_not_hold_up_a_pass(bench: Bench) -> None:
    bench.handed_in(FIRST)
    build = bench.build
    build.judge(bench.context, build.record.attempts[0], REVIEWER, notes=["A long name"])
    assert build.record.attempts[0].passed(REVIEWER)
    assert "NOTE: A long name" in bench.log
    assert bench.outputs == []


def test_the_limit_used_is_a_share_of_this_rounds_own_use(bench: Bench) -> None:
    bench.record.dollars, bench.record.round_two_from = 22.5, 15
    assert bench.build.limit_used() == 0.5
    bench.lock(bench.contract, CODEX)
    bench.record = Record(bench.fingerprint, tokens=2_250_000, round_two_from_tokens=1_500_000)
    assert bench.build.limit_used() == 0.5


@pytest.mark.parametrize("dollars,tokens,share", [(12, 150_000, 0.8), (3, 1_350_000, 0.9)])
def test_a_mixed_teams_limit_used_is_that_of_the_nearest(
    bench: Bench, dollars: float, tokens: int, share: float,
) -> None:
    bench.lock(bench.contract, SPLICE, "enforcer=Codex/gpt-6.2-sol")
    bench.record = Record(bench.fingerprint, dollars=dollars, tokens=tokens)
    assert bench.build.limit_used() == share
