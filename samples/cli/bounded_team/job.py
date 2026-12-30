"""What the Build and Release runbooks share: the parameters, the contract, asking an
agent, and how to stop."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn, TypeVar

from astromech.operations import PreIssuanceFailure, ProviderTerminalFailure
from astromech.runner import StageContext, StageOutput

from . import usage
from .agent import AgentStopped, BadAnswer
from .candidate import bring_back, changed_files, ignored_files, tree_id
from .lock import load_locked
from .record import RunRecord
from .roles import approved_role
from .runlog import Level, Speaker
from .setupcheck import open_log, path_parameter
from .vendors import ask

T = TypeVar("T")

# For a stage that wasn't needed: the panel says it was skipped.
NOT_NEEDED = StageOutput(nothing_to_do=True)


class Job:
    """One run's parameters and record. The contract is checked again each time.

    Each runbook adds its own record, and `path`, the file it is kept in.
    """

    record: RunRecord
    path: Path

    def __init__(self, ctx: StageContext) -> None:
        self._ctx = ctx
        self.log = open_log(ctx)
        self.work = path_parameter(ctx.parameters, "work")
        self.state = path_parameter(ctx.parameters, "state")
        self.contract_path = path_parameter(ctx.parameters, "contract")
        self.fingerprint = ctx.parameters.get("fingerprint", "").strip().lower()
        self.contract = load_locked(self.contract_path, self.fingerprint)

    def same_contract(self) -> None:
        if self.record.contract != self.fingerprint:
            self.give_up("this run began with a different contract")

    def save(self) -> None:
        self._ctx.ensure_lease()  # still our run? Then it is safe to write.
        self.record.save(self.path)
        usage.set_limit(self.log, self.limit_used())

    def limit_used(self) -> float | None:
        """How much of what it may use is gone, from 0 to 1, if it has a limit."""
        return None

    def say(self, message: str, level: Level = Level.INFO,
            by: Speaker = Speaker.ASTROMECH) -> None:
        self.log.write(by, message, level)

    def stop(self, problem: str) -> NoReturn:
        """Stop for now. Put it right and the same run carries on."""
        self.say(problem, Level.ERROR)
        raise PreIssuanceFailure(problem)

    def give_up(self, problem: str) -> NoReturn:
        """Stop for good. It takes a new run, and perhaps a new contract."""
        self.say(problem, Level.ERROR)
        raise ProviderTerminalFailure(problem)

    def get_back(self, tree: str) -> str:
        """Get this job's code back, if a newer job has used the work copy since.
        Returns the fingerprint of the code that is there now."""
        now = tree_id(self.work)
        if bring_back(self.work, self.contract["commit"], tree, now):
            self.say("Another job has used the work copy since. Put this job's code back")
            now = tree_id(self.work)
        return now

    def leftovers(self, tree: str, now: str | None = None) -> list[str]:
        """Files that differ from `tree`, and files Git would never mention.

        `now` is the code's fingerprint, if it was taken a moment ago. Never pass one
        from before an agent worked: this is what finds out what the agent changed."""
        return sorted({*changed_files(self.work, tree, now or tree_id(self.work)),
                       *ignored_files(self.work)})

    def ask(self, speaker: Speaker, prompt: str, answer_format: Mapping[str, Any],
            check: Callable[[dict[str, Any]], T], claude: Sequence[str],
            attempt: int | None = None) -> T:
        """Ask until the answer can be used, or this run has no retries left."""
        role = approved_role(self.contract, speaker)
        note = ""
        while True:
            self.say(f"The {speaker.value} is working")
            try:
                return check(ask(role, prompt + note, answer_format,
                                 folder=self.work, log=self.log,
                                 attempt=attempt, spent=self._spent, used=self._used,
                                 claude=claude))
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

    def _spent(self, dollars: float) -> None:
        self.record.dollars += dollars
        self.save()

    def _used(self, tokens: int) -> None:
        self.record.tokens += tokens
        self.save()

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


class JobStage:
    """The parts that are the same for every stage here."""

    def observe(self, ctx: StageContext) -> str:
        return "not done by this run"

    def desired(self, ctx: StageContext) -> str | None:
        return None  # what happened is in the record, not somewhere to look
