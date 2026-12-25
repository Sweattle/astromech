"""The stages of the Build runbook.

    start        is everything ready?
    code-1       a Coder changes the code
    files-1      only the agreed files changed
    enforcer-1   it does what the contract says, and nothing else
    review-1     it has no bugs
    code-2 ...   the same again if attempt 1 was rejected, and once more after that
    accept       every judge passed exactly the code that is there now

A rejection doesn't fail its stage. It is written in the record, the rest of
that attempt has nothing to do, and the next Coder is told why. Once an attempt
is accepted, the later ones have nothing to do either.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from astromech.runner import StageContext, StageOutput

from .agent import BadAnswer
from .answers import NOT_ORDERS, quote, tidy
from .candidate import (
    begin_work, difference, ignored_files, put_back, tree_id, tree_of,
)
from .job import NOT_NEEDED, Job, JobStage
from .record import Attempt, Record, Verdict, load_record
from .roles import ATTEMPTS
from .runlog import Level, Speaker
from .setupcheck import (
    claude_problems, get_ready, head_commit, on_server,
)
from .verdict import (
    CONFLICT, ENFORCER_FORMAT, PASS, REVIEW_FORMAT, check_enforcer, check_review,
    enforcer_prompt, reviewer_prompt,
)

_CODER_FORMAT: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "conflict"],
    "properties": {"summary": {"type": "string"}, "conflict": {"type": "string"}},
}

_CODER = f"""\
You are the Coder. Change the code in this folder so that it meets the contract:
all of its requirements, and nothing else. You may change only the files the
contract lists. You can't run anything, and nobody runs it before the pull request.
{NOT_ORDERS}

Fill in:
- summary: what you changed, in a sentence or two.
- conflict: "" if you did the work. If the contract can't be met as written, say
  why here instead of guessing.
"""


class Build(Job):
    """What every stage needs."""

    record: Record

    def __init__(self, ctx: StageContext) -> None:
        super().__init__(ctx)
        self.path = self.state / f"{ctx.run_id}.build.json"
        self.record = (load_record(self.path) if self.path.exists()
                       else Record(self.fingerprint))
        self.same_contract()

    def judged(self, ctx: StageContext, number: int, by: Speaker) -> bool:
        """Whether `by` has nothing left to say about this attempt: it already has,
        there was no such attempt, or someone else has turned it down."""
        attempt = self.record.attempts[number - 1] if len(self.record.attempts) >= number else None
        if attempt is not None and attempt.judged_by(by):
            return True
        if attempt is None or attempt.rejection:
            ctx.record_output(NOT_NEEDED)
            return True
        self.get_back(attempt.tree)
        return False

    def judge(self, attempt: Attempt, by: Speaker, findings: Sequence[str] = (),
              notes: Sequence[str] = ()) -> None:
        """Write down a verdict: a pass if there are no findings."""
        attempt.verdicts.append(Verdict(
            by.value, not findings, attempt.tree, tuple(findings), tuple(notes)))
        self.save()
        if findings or by is not Speaker.ASTROMECH:
            self.say("REJECT" if findings else "PASS",
                     Level.ERROR if findings else Level.INFO, by)
        for finding in findings:
            self.say(finding, Level.ERROR, by)
        for note in notes:
            self.say(f"NOTE: {note}", by=by)

    def same_code(self, attempt: Attempt) -> None:
        """Stop unless the code is exactly what this attempt handed in."""
        different = self.leftovers(attempt.tree)
        if different:
            self.stop("the code in the work copy is not what the Coder handed in: "
                      + ", ".join(different))

    def not_agreed(self, base: str) -> list[str]:
        """Files that were changed but aren't on the contract's list."""
        return sorted({*self.leftovers(base)} - {f["path"] for f in self.contract["files"]})

class Start(JobStage):
    """Is everything ready?"""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        commit, publish = build.contract["commit"], build.contract["publish"]
        branch = publish["into"]
        problems = [*get_ready(build.work, build.state, publish["repo"], branch, build.log),
                    *claude_problems(self._claude)]
        if head_commit(build.work) != commit or on_server(build.work, branch) != commit:
            problems.append(f"{branch} has moved since the contract was written: plan it again")
        if build.contract["limits"]["attempts"] != ATTEMPTS:
            problems.append(f"the contract does not allow exactly {ATTEMPTS} attempts")
        if build.contract_path.is_relative_to(build.work):
            problems.append("the contract parameter is inside the work copy, where the "
                            "agents could change it")
        if problems:
            build.stop("; ".join(problems))
        hidden = ignored_files(build.work)
        if hidden:
            build.stop(f"the work copy has {len(hidden)} files that Git ignores, such as "
                       f"{hidden[0]}. Changes to them would not be seen: move them out")

        build.save()
        begin_work(build.work, commit)


class Code(JobStage):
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
        if attempts and rejection is None:  # the last attempt was accepted
            ctx.record_output(NOT_NEEDED)
            return
        build.say(f"Attempt {self._number} of {ATTEMPTS}")

        base = tree_of(build.work, build.contract["commit"])
        build.get_back(attempts[-1].tree if attempts else base)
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
            Speaker.CODER, prompt, _CODER_FORMAT, _check_coder, self._claude, self._number)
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


class AgreedFiles(JobStage):
    """Only the agreed files changed."""

    def __init__(self, number: int) -> None:
        self._number = number

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        if build.judged(ctx, self._number, Speaker.ASTROMECH):
            return
        attempt = build.record.attempts[self._number - 1]

        extra = build.not_agreed(tree_of(build.work, build.contract["commit"]))
        if not extra:
            build.same_code(attempt)
        build.judge(attempt, Speaker.ASTROMECH,
                    [f"{path}: not a file the contract lets you change" for path in extra])


class Review(JobStage):
    """The Enforcer or the Code Reviewer reads the change and gives a verdict."""

    def __init__(self, number: int, judge: Speaker, claude: Sequence[str] = ("claude",)) -> None:
        self._number = number
        self._judge = judge
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        if build.judged(ctx, self._number, self._judge):
            return
        attempt = build.record.attempts[self._number - 1]
        build.same_code(attempt)
        tree = attempt.tree

        base = tree_of(build.work, build.contract["commit"])
        change = difference(build.work, base, tree)
        if self._judge is Speaker.ENFORCER:
            wanted = [item["id"] for item in build.contract["requirements"]]
            verdict, findings, notes = build.ask(
                self._judge, enforcer_prompt(build.for_agents(), change), ENFORCER_FORMAT,
                lambda answer: check_enforcer(answer, wanted, build.work, tree), self._claude,
                self._number)
        else:
            verdict, findings, notes = build.ask(
                self._judge, reviewer_prompt(build.for_agents(), change), REVIEW_FORMAT,
                check_review, self._claude, self._number)

        build.same_code(attempt)  # a verdict on code that has since changed is worth nothing
        if verdict == CONFLICT:
            build.give_up(f"the {self._judge.value} says the contract can't be met: "
                          + "; ".join(findings))
        assert bool(findings) != (verdict == PASS)  # verdict.py has made sure
        build.judge(attempt, self._judge, findings, notes)


class Accept(JobStage):
    """The end: was an attempt accepted, and is that still the code that is there?"""

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        last = build.record.attempts[-1]
        if not last.accepted:
            findings = last.rejection.findings if last.rejection else ()
            build.give_up(f"all {len(build.record.attempts)} attempts were rejected. The last "
                          f"one because: {'; '.join(findings)}")
        build.get_back(last.tree)
        build.same_code(last)
        build.say(f"Accepted on attempt {len(build.record.attempts)}")
        ctx.record_output(StageOutput(
            digests=(last.tree, build.fingerprint),
            text=f"accepted on attempt {len(build.record.attempts)}"))


def _check_coder(answer: Mapping[str, Any]) -> tuple[str, str]:
    try:
        summary, conflict = tidy(answer["summary"]), answer["conflict"]
        return summary, tidy(conflict) if conflict.strip() else ""
    except (KeyError, TypeError, AttributeError) as error:
        raise BadAnswer(f"part of the answer is missing or the wrong shape: {error}") from error
