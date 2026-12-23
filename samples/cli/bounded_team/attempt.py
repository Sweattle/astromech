"""The stages of the Build runbook.

    start        is everything ready, and do the checks pass before any change?
    code-1       a Coder changes the code
    checks-1     only the agreed files changed, and the tests pass
    enforcer-1   it does what the contract says, and nothing else
    review-1     it has no bugs
    code-2 ...   the same again if attempt 1 was rejected, and once more after that
    accept       every judge passed exactly the code that is there now

A rejection doesn't fail its stage. It is written in the record, the rest of
that attempt has nothing to do, and the next Coder is told why. Once an attempt
is accepted, the later ones have nothing to do either.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

from astromech.operations import PreIssuanceFailure, ProviderTerminalFailure
from astromech.runner import StageContext, StageOutput

from .agent import AgentStopped, BadAnswer, ask
from .answers import NOT_ORDERS, quote, tidy
from .candidate import (
    changed_files, difference, ignored_files, put_back, tree_id, tree_of,
)
from .checks import run_checks
from .lock import load_locked
from .record import Attempt, Record, Verdict, load_record
from .roles import ATTEMPTS, approved_role
from .runlog import Level, Speaker
from .setupcheck import (
    claude_problems, folder_problems, git_problems, head_commit, main_on_server, open_log,
    path_input,
)
from .verdict import (
    CONFLICT, ENFORCER_FORMAT, PASS, REVIEW_FORMAT, check_enforcer, check_review,
    enforcer_prompt, reviewer_prompt,
)

T = TypeVar("T")

_CODER_FORMAT: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "conflict"],
    "properties": {"summary": {"type": "string"}, "conflict": {"type": "string"}},
}

_CODER = f"""\
You are the Coder. Change the code in this folder so that it meets the contract:
all of its requirements, and nothing else. You may change only the files the
contract lists. You can't run anything. The tests are run for you afterwards.
{NOT_ORDERS}

Fill in:
- summary: what you changed, in a sentence or two.
- conflict: "" if you did the work. If the contract can't be met as written, say
  why here instead of guessing.
"""


class Build:
    """What every stage needs. The contract is checked again each time it is made."""

    def __init__(self, ctx: StageContext) -> None:
        self._ctx = ctx
        self.log = open_log(ctx)
        self.work = path_input(ctx.inputs, "work")
        # Not resolved: in a virtual environment that could lead to the Python
        # it was made from, which doesn't have the test tools.
        path_input(ctx.inputs, "python")
        self.python = Path(os.path.abspath(ctx.inputs["python"].strip()))
        self.contract_path = path_input(ctx.inputs, "contract")
        self.fingerprint = ctx.inputs.get("fingerprint", "").strip().lower()
        self.contract = load_locked(self.contract_path, self.fingerprint)
        self.path = path_input(ctx.inputs, "state") / f"{ctx.run_id}.build.json"
        self.record = (load_record(self.path) if self.path.exists()
                       else Record(self.fingerprint))
        if self.record.contract != self.fingerprint:
            self.give_up("this run began with a different contract")

    def save(self) -> None:
        self._ctx.ensure_lease()  # still our run? Then it is safe to write.
        self.record.save(self.path)

    def say(self, message: str, level: Level = Level.INFO,
            by: Speaker = Speaker.ASTROMECH) -> None:
        self.log.write(by, message, level)

    def stop(self, problem: str) -> None:
        """Stop for now. Put it right and the same run carries on."""
        self.say(problem, Level.ERROR)
        raise PreIssuanceFailure(problem)

    def give_up(self, problem: str) -> None:
        """Stop for good. It takes a new run, and perhaps a new contract."""
        self.say(problem, Level.ERROR)
        raise ProviderTerminalFailure(problem)

    def attempt(self, number: int) -> Attempt | None:
        """This attempt, if it has begun and is still waiting for verdicts."""
        if len(self.record.attempts) < number:
            return None
        attempt = self.record.attempts[number - 1]
        return None if attempt.rejection or attempt.accepted else attempt

    def judge(self, attempt: Attempt, by: Speaker, findings: Sequence[str] = ()) -> None:
        """Write down a verdict: a pass if there are no findings."""
        attempt.verdicts.append(Verdict(by.value, not findings, attempt.tree, tuple(findings)))
        self.save()
        self.say("REJECT" if findings else "PASS",
                 Level.ERROR if findings else Level.INFO, by)
        for finding in findings:
            self.say(finding, Level.ERROR, by)

    def same_code(self, attempt: Attempt) -> None:
        """Stop unless the code is exactly what this attempt handed in."""
        different = self.leftovers(attempt.tree)
        if different:
            self.stop("the code in the work copy is not what the Coder handed in: "
                      + ", ".join(different))

    def not_agreed(self, base: str) -> list[str]:
        """Files that were changed but aren't on the contract's list."""
        return sorted({*self.leftovers(base)} - {f["path"] for f in self.contract["files"]})

    def leftovers(self, tree: str) -> list[str]:
        """Files that differ from `tree`, and files Git would never mention."""
        return sorted({*changed_files(self.work, tree, tree_id(self.work)),
                       *ignored_files(self.work)})

    def ask(self, speaker: Speaker, prompt: str, answer_format: Mapping[str, Any],
            check: Callable[[dict[str, Any]], T], claude: Sequence[str]) -> T:
        """Ask until the answer can be used, or this run has no retries left."""
        role = approved_role(self.contract, speaker)
        note = ""
        while True:
            self.say(f"Asking the {speaker.value}")
            try:
                return check(ask(role, prompt + note, answer_format,
                                 folder=self.work, log=self.log, claude=claude))
            except AgentStopped as error:
                self.stop(str(error))
            except BadAnswer as error:
                problem = f"the {speaker.value}'s answer can't be used: {error}"
                note = f"\n\nAn earlier answer could not be used: {error}\n"
            if self.record.retries_used >= self.contract["limits"]["retries"]:
                self.give_up(f"{problem}. There are no retries left")
            self.record.retries_used += 1
            self.save()
            self.say(problem, Level.WARNING)

    def for_agents(self) -> str:
        """The part of the contract the team works from.

        The Planner's own ideas are left out: you didn't ask for them.
        """
        return json.dumps({
            "job": self.contract["job"],
            "requirements": self.contract["requirements"],
            "files": [file["path"] for file in self.contract["files"]],
            "not_in_scope": self.contract["not_in_scope"],
        }, indent=2, ensure_ascii=False)

    def run_checks(self) -> str:
        """Run the tests, then make sure they didn't touch the contract or the record."""
        before = self.path.read_bytes()
        problem = run_checks(self.contract["checks"], self.python, self.work,
                             self.contract["limits"]["check_minutes"])
        load_locked(self.contract_path, self.fingerprint)
        if not self.path.exists() or self.path.read_bytes() != before:
            self.give_up("the run's record changed while the tests ran, so it can't be trusted")
        if head_commit(self.work) != self.contract["commit"]:
            self.give_up("the work copy moved to another commit while the tests ran")
        return problem


class _Stage:
    """The parts that are the same for every stage here."""

    def observe(self, ctx: StageContext) -> str:
        return "not done by this run"

    def desired(self, ctx: StageContext) -> str | None:
        return None  # what happened is in the record, not somewhere to look


class Start(_Stage):
    """Is everything ready, and do the checks pass before anyone changes anything?"""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        problems = [*folder_problems(build.work, build.path.parent),
                    *git_problems(build.work), *claude_problems(self._claude)]
        commit = build.contract["commit"]
        if head_commit(build.work) != commit or main_on_server(build.work) != commit:
            problems.append("main has moved since the contract was written: plan it again")
        if build.contract["limits"]["attempts"] != ATTEMPTS:
            problems.append(f"the contract does not allow exactly {ATTEMPTS} attempts")
        for name, path in (("contract", build.contract_path), ("python", build.python)):
            if path.is_relative_to(build.work):
                problems.append(f"the {name} input is inside the work copy, where the "
                                "agents could change it")
        if not build.python.is_file():
            problems.append(f"there is no Python at {build.python}: check the python input")
        if problems:
            build.stop("; ".join(problems))
        hidden = ignored_files(build.work)
        if hidden:
            build.stop(f"the work copy has {len(hidden)} files that Git ignores, such as "
                       f"{hidden[0]}. Changes to them would not be seen: move them out")

        build.save()
        build.say("Running the checks before any change")
        problem = build.run_checks()
        left = build.leftovers(tree_of(build.work, commit))
        if left:
            build.stop("running the checks leaves files behind: " + ", ".join(left[:5]))
        if problem:
            build.stop(f"the checks fail before any change is made. {problem}")
        build.say("Ready. The checks pass")


class Code(_Stage):
    """A Coder does the work, or puts right what was rejected."""

    def __init__(self, number: int, claude: Sequence[str] = ("claude",)) -> None:
        self._number = number
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        attempts = build.record.attempts
        if len(attempts) >= self._number:
            return  # this attempt was written down just before the run was cut off
        rejection = attempts[-1].rejection if attempts else None
        if attempts and rejection is None:
            return  # the last attempt was accepted
        build.say(f"Attempt {self._number} of {ATTEMPTS}")

        base = tree_of(build.work, build.contract["commit"])
        if rejection:
            # A Coder can't delete files, so it couldn't undo these itself.
            extra = build.not_agreed(base)
            if extra:
                build.say(f"Putting back what was not agreed: {', '.join(extra)}")
                put_back(build.work, extra, base)

        prompt = "\n".join([_CODER, "The contract:", quote("contract", build.for_agents())])
        if rejection:
            prompt += "\n".join([
                "", "", "An earlier attempt was rejected. Its change is still in the code:",
                quote("change", difference(build.work, base, tree_id(build.work))),
                "", f"What the {rejection.by} said must be put right:",
                quote("findings", "\n".join(rejection.findings))])
        summary, conflict = build.ask(
            Speaker.CODER, prompt, _CODER_FORMAT, _check_coder, self._claude)
        if head_commit(build.work) != build.contract["commit"]:
            build.give_up("the work copy moved to another commit while the Coder worked")
        if conflict:
            build.give_up(f"the Coder says the contract can't be met: {conflict}")
        build.say(f"DONE: {summary}", by=Speaker.CODER)

        before = attempts[-1].tree if attempts else base
        attempt = Attempt(tree_id(build.work))
        attempts.append(attempt)
        if attempt.tree == before:
            build.judge(attempt, Speaker.ASTROMECH, ["The Coder changed nothing"])
        else:
            build.save()


class Checks(_Stage):
    """Only the agreed files changed, and the tests pass."""

    def __init__(self, number: int) -> None:
        self._number = number

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        attempt = build.attempt(self._number)
        if attempt is None or attempt.judged_by(Speaker.ASTROMECH):
            return

        # This comes first: code that shouldn't be there must never be run.
        extra = build.not_agreed(tree_of(build.work, build.contract["commit"]))
        if extra:
            build.judge(attempt, Speaker.ASTROMECH,
                        [f"{path}: not a file the contract lets you change" for path in extra])
            return
        build.same_code(attempt)

        build.say("Running the checks")
        problem = build.run_checks()
        left = build.leftovers(attempt.tree)
        if left:
            problem = "\n".join(filter(None, [
                problem, "Running the tests changed files: " + ", ".join(left)]))
            put_back(build.work, left, attempt.tree)
        build.judge(attempt, Speaker.ASTROMECH, [problem] if problem else [])


class Review(_Stage):
    """The Enforcer or the Code Reviewer reads the change and gives a verdict."""

    def __init__(self, number: int, judge: Speaker, claude: Sequence[str] = ("claude",)) -> None:
        self._number = number
        self._judge = judge
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        attempt = build.attempt(self._number)
        if attempt is None or attempt.judged_by(self._judge):
            return
        build.same_code(attempt)
        tree = attempt.tree

        base = tree_of(build.work, build.contract["commit"])
        change = difference(build.work, base, tree)
        if self._judge is Speaker.ENFORCER:
            wanted = [item["id"] for item in build.contract["requirements"]]
            verdict, findings, notes = build.ask(
                self._judge, enforcer_prompt(build.for_agents(), change), ENFORCER_FORMAT,
                lambda answer: check_enforcer(answer, wanted, build.work, tree), self._claude)
        else:
            verdict, findings, notes = build.ask(
                self._judge, reviewer_prompt(build.for_agents(), change), REVIEW_FORMAT,
                check_review, self._claude)

        build.same_code(attempt)  # a verdict on code that has since changed is worth nothing
        for note in notes:
            build.say(f"NOTE: {note}", by=self._judge)
        if verdict == CONFLICT:
            build.give_up(f"the {self._judge.value} says the contract can't be met: "
                          + "; ".join(findings))
        assert bool(findings) != (verdict == PASS)  # verdict.py has made sure
        build.judge(attempt, self._judge, findings)


class Accept(_Stage):
    """The end: was an attempt accepted, and is that still the code that is there?"""

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        last = build.record.attempts[-1]
        if not last.accepted:
            findings = last.rejection.findings if last.rejection else ()
            build.give_up(f"all {len(build.record.attempts)} attempts were rejected. The last "
                          f"one because: {'; '.join(findings)}")
        build.same_code(last)
        build.say(f"Accepted on attempt {len(build.record.attempts)}. "
                  f"The code's fingerprint: {last.tree}")
        ctx.record_output(StageOutput(
            digests=(last.tree, build.fingerprint),
            text=f"accepted on attempt {len(build.record.attempts)}"))


def _check_coder(answer: Mapping[str, Any]) -> tuple[str, str]:
    try:
        summary, conflict = tidy(answer["summary"]), answer["conflict"]
        return summary, tidy(conflict) if conflict.strip() else ""
    except (KeyError, TypeError, AttributeError) as error:
        raise BadAnswer(f"part of the answer is missing or the wrong shape: {error}") from error
