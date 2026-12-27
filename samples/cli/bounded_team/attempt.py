"""The stages of the Build runbook.

    start        is everything ready?
    code-1       a Coder changes the code
    files-1      only the agreed files changed
    enforcer-1   it does what the contract says, and nothing else
    review-1     it has no bugs
    code-2 ...   the same again for as long as something is rejected
    round-2      three strikes: the owner says whether it may go on
    r2-code-1 ...  the second round
    accept       this is exactly the code that was passed

A rejection doesn't fail its stage. It is written in the record, and the next
Coder is told why. What counts as a strike is in record.py.

The Enforcer is finished once it passes the code. If the Code Reviewer then finds
a bug, the Code Reviewer checks the fix, and that the fix kept what the Enforcer
passed. Stages that turn out not to be needed have nothing to do.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from astromech.runner import StageContext, StageOutput

from . import usage
from .agent import BadAnswer
from .answers import NOT_ORDERS, quote, tidy
from .candidate import (
    begin_work, difference, ignored_files, put_back, tree_id, tree_of,
)
from .job import NOT_NEEDED, Job, JobStage, T
from .record import Attempt, Record, Verdict, load_record
from .roles import GOES, ROUNDS, STRIKES, team_by_ai
from .runlog import Level, Speaker
from .setupcheck import get_ready, head_commit, on_server, team_problems
from .verdict import (
    CONFLICT, ENFORCER_FORMAT, PASS, REVIEW_FORMAT, check_enforcer, check_review,
    confirmer_prompt, enforcer_prompt, reviewer_prompt,
)

# For a stage that sent the code back: the panel says so on its light.
_SENT_BACK = StageOutput(sent_back=True)
_NOTHING = "The Coder changed nothing"

# The Build runs, by their records, whose AI this process has found ready. Carrying on with
# one that stopped is a new process, so that looks again.
_ready: set[Path] = set()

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

    def ai_problems(self, claude: Sequence[str]) -> list[str]:
        """What stops the contract's AIs, or their models. Asking uses no tokens."""
        return team_problems({ai: [member["model"] for member in members]
                              for ai, members in team_by_ai(self.contract).items()}, claude)

    def ask(self, speaker: Speaker, prompt: str, answer_format: Mapping[str, Any],
            check: Callable[[dict[str, Any]], T], claude: Sequence[str],
            attempt: int | None = None) -> T:
        # `start` looks first. This is for a run that carries on after it.
        if self.path not in _ready:
            if problems := self.ai_problems(claude):
                self.stop("; ".join(problems))
            _ready.add(self.path)
        return super().ask(speaker, prompt, answer_format, check, claude, attempt)

    def stop(self, problem: str) -> NoReturn:
        _ready.discard(self.path)
        super().stop(problem)

    def stuck(self) -> str | None:
        """Why this round can't go on, or None if it can."""
        limits = self.contract["limits"]
        return self.record.stuck(limits["strikes"], limits.get("dollars"),
                                 limits.get("tokens"))

    def attempt(self, number: int) -> Attempt | None:
        """The attempt that the stages with this number belong to, if there was one."""
        return next((one for one in self.record.attempts if one.number == number), None)

    def judge(self, ctx: StageContext, attempt: Attempt, by: Speaker,
              findings: Sequence[str] = (), notes: Sequence[str] = (), *,
              again: bool = False, met: Sequence[str] = ()) -> None:
        """Write down a verdict: a pass if there are no findings."""
        before = len(self.record.strikes)
        attempt.verdicts.append(Verdict(
            by.value, not findings, attempt.tree, tuple(findings), tuple(notes),
            again, tuple(met)))
        self.save()
        if findings or by is not Speaker.ASTROMECH:
            self.say("REJECT" if findings else "PASS",
                     Level.ERROR if findings else Level.INFO, by)
        for finding in findings:
            self.say(finding, Level.ERROR, by)
        for note in notes:
            self.say(f"NOTE: {note}", by=by)
        if not findings:
            return
        ctx.record_output(_SENT_BACK)
        strikes = len(self.record.strikes)
        self.say(f"Strike {strikes} of {self.contract['limits']['strikes']}"
                 if strikes > before else "First look, so it isn't a strike", Level.WARNING)
        why = self.stuck()
        if why and self.round == 1:  # at the end of Round 2, `accept` says it
            self.say(f"Round {self.round} is over: {why}", Level.ERROR)

    @property
    def round(self) -> int:
        return 1 if self.record.round_two is None else 2

    def limit_used(self) -> float | None:
        """The share of whichever limit is nearest. A mixed team has both."""
        limits, record = self.contract["limits"], self.record
        shares = []
        if "dollars" in limits:
            shares.append((record.dollars - record.round_two_from) / float(limits["dollars"]))
        if "tokens" in limits:
            shares.append((record.tokens - record.round_two_from_tokens) / float(limits["tokens"]))
        return max(shares)

    def same_code(self, attempt: Attempt, now: str | None = None) -> None:
        """Stop unless the code is exactly what this attempt handed in."""
        different = self.leftovers(attempt.tree, now)
        if different:
            self.stop("the code in the work copy is not what the Coder handed in: "
                      + ", ".join(different))

    def not_agreed(self, base: str, now: str) -> list[str]:
        """Files that were changed but aren't on the contract's list."""
        return sorted({*self.leftovers(base, now)} - {f["path"] for f in self.contract["files"]})


class Start(JobStage):
    """Is everything ready?"""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        commit, publish = build.contract["commit"], build.contract["publish"]
        branch = publish["into"]
        problems = [*get_ready(build.work, build.state, publish["repo"], branch, build.log),
                    *build.ai_problems(self._claude)]
        server = on_server(build.work, branch)
        if not server:
            problems.append(f"could not find {branch} on the server: check the network")
        if head_commit(build.work) != commit or server not in ("", commit):
            problems.append(f"{branch} has moved since the contract was written: plan it again")
        limits = build.contract["limits"]
        if (limits.get("strikes"), limits.get("rounds")) != (STRIKES, ROUNDS):
            problems.append(f"the contract does not allow {ROUNDS} rounds of {STRIKES} "
                            "strikes: plan it again")
        if build.contract_path.is_relative_to(build.work):
            problems.append("the contract parameter is inside the work copy, where the "
                            "agents could change it")
        if problems:
            build.stop("; ".join(problems))
        _ready.add(build.path)
        hidden = ignored_files(build.work)
        if hidden:
            build.stop(f"the work copy has {len(hidden)} files that Git ignores, such as "
                       f"{hidden[0]}. Changes to them would not be seen: move them out")

        usage.begin(build.log, build.contract_path.name.removesuffix(".locked.json"))
        build.save()
        begin_work(build.work, commit)


class Code(JobStage):
    """A Coder does the work, or puts right what was rejected."""

    def __init__(self, number: int, strikes: int, claude: Sequence[str] = ("claude",)) -> None:
        self._number = number
        self._strikes = strikes  # it's for when the round has had this many
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        record, attempts = build.record, build.record.attempts
        already = build.attempt(self._number)
        if already is not None:  # written down just before the run was cut off
            if _changed_nothing(already):
                ctx.record_output(_SENT_BACK)
            return
        if record.accepted or build.stuck() or len(record.strikes) != self._strikes:
            ctx.record_output(NOT_NEEDED)
            return
        go = len(attempts) + 1
        build.say(f"Round {build.round}, attempt {go}")

        base = tree_of(build.work, build.contract["commit"])
        now = build.get_back(attempts[-1].tree if attempts else base)
        wrong = record.still_wrong()
        if wrong:
            # A Coder can't delete files, so it couldn't undo these itself.
            extra = build.not_agreed(base, now)
            if extra:
                build.say(f"Putting back what was not agreed: {', '.join(extra)}")
                put_back(build.work, extra, base)
                now = tree_id(build.work)

        prompt = "\n".join([_CODER, "The contract:", quote("contract", build.for_agents())])
        if wrong:
            open_now = [finding for verdict in wrong for finding in verdict.findings]
            fixed = [text for text in record.problems() if text not in open_now]
            prompt += "\n".join([
                "", "", "An earlier attempt was rejected. Its change is still in the code:",
                quote("change", difference(build.work, base, now)),
                *(part for verdict in wrong for part in (
                    "", f"What the {verdict.by} said must be put right:",
                    quote("findings", "\n".join(verdict.findings)))),
                *(["", "Found and fixed before. Don't bring these back:",
                   quote("fixed", "\n".join(fixed))] if fixed else [])])
        summary, conflict = build.ask(
            Speaker.CODER, prompt, _CODER_FORMAT, _check_coder, self._claude, go)
        if head_commit(build.work) != build.contract["commit"]:
            build.give_up("the work copy moved to another commit while the Coder worked")
        if conflict:
            build.give_up(f"the Coder says the contract can't be met: {conflict}")
        build.say(f"DONE: {summary}", by=Speaker.CODER)

        before = attempts[-1].tree if attempts else base
        attempt = Attempt(tree_id(build.work), number=self._number)
        again = bool(attempts)
        attempts.append(attempt)
        if attempt.tree == before:
            build.judge(ctx, attempt, Speaker.ASTROMECH, [_NOTHING], again=again)
        else:
            build.save()


class AgreedFiles(JobStage):
    """Only the agreed files changed."""

    def __init__(self, number: int) -> None:
        self._number = number

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        attempt = build.attempt(self._number)
        if attempt is None or _changed_nothing(attempt):
            ctx.record_output(NOT_NEEDED)
            return
        if attempt.judged_by(Speaker.ASTROMECH):  # written down before the run was cut off
            if attempt.passed(Speaker.ASTROMECH) is None:
                ctx.record_output(_SENT_BACK)
            return
        base, now = tree_of(build.work, build.contract["commit"]), tree_id(build.work)
        extra = [f"{path}: not a file the contract lets you change"
                 for path in build.not_agreed(base, now)]
        said = {finding for one in build.record.attempts for verdict in one.verdicts
                for finding in verdict.findings}
        if not extra:
            build.same_code(attempt, now)
        build.judge(ctx, attempt, Speaker.ASTROMECH, extra,
                    again=any(one in said for one in extra))


class Review(JobStage):
    """The Enforcer or the Code Reviewer reads the change and gives a verdict."""

    def __init__(self, number: int, judge: Speaker, claude: Sequence[str] = ("claude",)) -> None:
        self._number = number
        self._judge = judge
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        record, attempt = build.record, build.attempt(self._number)
        said = next((v for v in attempt.verdicts if v.by == self._judge.value), None) \
            if attempt else None
        if said is not None:  # written down just before the run was cut off
            if not said.passed:
                ctx.record_output(_SENT_BACK)
            return
        enforced = record.enforced
        if attempt is None or attempt.rejection or (
                self._judge is Speaker.ENFORCER and enforced is not None):
            ctx.record_output(NOT_NEEDED)
            return
        build.same_code(attempt, build.get_back(attempt.tree))
        tree, contract, earlier = attempt.tree, build.for_agents(), record.problems()

        base = tree_of(build.work, build.contract["commit"])
        change = difference(build.work, base, tree)
        wanted = [item["id"] for item in build.contract["requirements"]]
        go = len(record.attempts)
        if self._judge is Speaker.CODE_REVIEWER and enforced and enforced.tree == tree:
            answer = build.ask(
                self._judge, reviewer_prompt(contract, change, earlier), REVIEW_FORMAT,
                lambda said: check_review(said, len(earlier)), self._claude, go)
        else:
            prompt = (enforcer_prompt(contract, change, earlier) if enforced is None
                      else confirmer_prompt(contract, change, earlier, enforced.met))
            answer = build.ask(
                self._judge, prompt, ENFORCER_FORMAT,
                lambda said: check_enforcer(said, wanted, build.work, tree, len(earlier)),
                self._claude, go)

        build.same_code(attempt)  # a verdict on code that has since changed is worth nothing
        if answer.verdict == CONFLICT:
            build.give_up(f"the {self._judge.value} says the contract can't be met: "
                          + "; ".join(answer.findings))
        assert bool(answer.findings) != (answer.verdict == PASS)  # verdict.py has made sure
        build.judge(ctx, attempt, self._judge, answer.findings, answer.notes,
                    again=answer.again, met=answer.met)


class SecondRound(JobStage):
    """Round 1 is stuck, so the owner decides. A build that isn't stuck asks nobody."""

    def approval_needed(self, ctx: StageContext) -> bool:
        return Build(ctx).stuck() is not None

    def for_approval(self, ctx: StageContext) -> str:
        build = Build(ctx)
        record, limits = build.record, build.contract["limits"]
        in_dollars, in_tokens = "dollars" in limits, "tokens" in limits
        # In a mixed team only some say what they cost.
        claudes, others = ((" for Claude Code's part", " for the others'")
                           if in_dollars and in_tokens else ("", ""))
        spent = ([f"Spent so far: ${record.dollars:.2f} at list price{claudes}."]
                 if in_dollars else [])
        used = [f"Used so far: {record.tokens:,} tokens{others}."] if in_tokens else []
        more = (f", and up to ${limits['more_dollars']:g} more{claudes}"
                if limits.get("more_dollars") else "")
        return "\n".join([
            f"Round 1 is over: {build.stuck()}.",
            "", "Still wrong:",
            *(f"- {verdict.by}: {finding}"
              for verdict in record.still_wrong() for finding in verdict.findings),
            "", "What was tried:",
            *(f"- Attempt {number}: " + ("; ".join(
                f"{v.by} {'passed it' if v.passed else 'sent it back'}"
                for v in attempt.verdicts
                if not (v.passed and v.by == Speaker.ASTROMECH.value)))
              for number, attempt in enumerate(record.attempts, start=1)),
            "", *spent, *used,
            "", f"If you approve, Round 2 starts: {limits['strikes']} more strikes{more}. "
            "There is no Round 3.",
            "If you don't, it stays stopped and nothing is published. The request may need "
            "to be clearer."])

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        if build.record.round_two is None:
            build.record.round_two = len(build.record.attempts)
            build.record.round_two_from = build.record.dollars
            build.record.round_two_from_tokens = build.record.tokens
            build.save()


class Accept(JobStage):
    """The end: was an attempt accepted, and is that still the code that is there?"""

    def act(self, ctx: StageContext) -> None:
        build = Build(ctx)
        record = build.record
        last = record.attempts[-1]
        if not record.accepted:
            build.give_up(f"Round {build.round} is over: {build.stuck()}. Still wrong: "
                          + "; ".join(finding for verdict in record.still_wrong()
                                      for finding in verdict.findings))
        build.same_code(last, build.get_back(last.tree))
        build.say(f"Accepted on attempt {len(record.attempts)}")
        ctx.record_output(StageOutput(
            digests=(last.tree, build.fingerprint), text=f"accepted on attempt {len(record.attempts)}"))


def _changed_nothing(attempt: Attempt) -> bool:
    return any(_NOTHING in verdict.findings for verdict in attempt.verdicts)


def _check_coder(answer: Mapping[str, Any]) -> tuple[str, str]:
    try:
        summary, conflict = tidy(answer["summary"]), answer["conflict"]
        return summary, tidy(conflict) if conflict.strip() else ""
    except (KeyError, TypeError, AttributeError) as error:
        raise BadAnswer(f"part of the answer is missing or the wrong shape: {error}") from error
