"""What the Build and Release runbooks share: the parameters, the contract, asking an
agent, running the checks, and how to stop."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn, TypeVar

from astromech.operations import PreIssuanceFailure, ProviderTerminalFailure
from astromech.runner import StageContext

from .agent import AgentStopped, BadAnswer, ask
from .candidate import bring_back, changed_files, git_settings, ignored_files, tree_id
from .checks import run_checks
from .lock import load_locked
from .record import RunRecord
from .roles import approved_role
from .runlog import Level, Speaker
from .setupcheck import head_commit, open_log, path_parameter, tools_parameter

T = TypeVar("T")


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
        self.tools = tools_parameter(ctx.parameters)
        self.contract_path = path_parameter(ctx.parameters, "contract")
        self.fingerprint = ctx.parameters.get("fingerprint", "").strip().lower()
        self.contract = load_locked(self.contract_path, self.fingerprint)

    def same_contract(self) -> None:
        if self.record.contract != self.fingerprint:
            self.give_up("this run began with a different contract")

    def save(self) -> None:
        self._ctx.ensure_lease()  # still our run? Then it is safe to write.
        self.record.save(self.path)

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

    def get_back(self, tree: str) -> None:
        """Get this job's code back, if a newer job has used the work copy since."""
        if bring_back(self.work, self.contract["commit"], tree):
            self.say("Another job has used the work copy since. Put this job's code back")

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
        """Run the tests, then make sure they didn't touch the contract, the record or Git."""
        before = self.path.read_bytes()
        settings = git_settings(self.work)
        problem = run_checks(self.contract["checks"], self.tools, self.work,
                             self.contract["limits"]["check_minutes"])
        load_locked(self.contract_path, self.fingerprint)
        if not self.path.exists() or self.path.read_bytes() != before:
            self.give_up("the run's record changed while the tests ran, so it can't be trusted")
        if head_commit(self.work) != self.contract["commit"]:
            self.give_up("the work copy moved to another commit while the tests ran")
        if git_settings(self.work) != settings:
            self.give_up("the work copy's Git settings changed while the tests ran")
        return problem


class JobStage:
    """The parts that are the same for every stage here."""

    def observe(self, ctx: StageContext) -> str:
        return "not done by this run"

    def desired(self, ctx: StageContext) -> str | None:
        return None  # what happened is in the record, not somewhere to look
