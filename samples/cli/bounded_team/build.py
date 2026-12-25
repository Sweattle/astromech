"""The Build runbook: does the job in a locked contract, round by round.

    astromech run --store sqlite --runbook samples.cli.bounded_team.build:runbook \\
        --run-id build-1 --resource <the project> \\
        --parameter work=<the agents' copy> --parameter state=<the state folder> \\
        --parameter contract=<the locked contract> --parameter fingerprint=<its fingerprint>

The fingerprint is what Plan recorded when the contract was approved, so a
contract that was changed since is caught here. In a runbook set, it is
$(Plan.fingerprint). The repo and the branch are in the contract.

A bug a reviewer finds goes straight back to the Coder. If Build is stuck, or has
spent what the contract allows, it stops at `more-rounds` and asks the owner.

It writes code and has it reviewed. It never runs that code or the project's
tests: those run where the pull request is opened.

It ends with the accepted code in the work copy, not committed. Nothing leaves
this computer.
"""

from __future__ import annotations

from astromech.models import Parameter, Stage
from astromech.runner import Runbook, StageHandler

from .attempt import Accept, Code, MoreRounds, Review, Start
from .roles import MORE_ROUNDS, ROUNDS
from .runlog import Speaker
from .setupcheck import STATE, WORK


# What was agreed, for Build and Release.
CONTRACT = (
    Parameter("contract", "The approved spec: the .locked.json file Plan wrote", required=True),
    Parameter("fingerprint", "The approved spec's fingerprint, which Plan recorded",
              required=True),
)


def _rounds(first: int, last: int) -> list[tuple[Stage, StageHandler]]:
    return [step for number in range(first, last + 1) for step in (
        (Stage(f"code-{number}"), Code(number)),
        (Stage(f"review-{number}"), Review(number, Speaker.CODE_REVIEWER)),
        (Stage(f"enforcer-{number}"), Review(number, Speaker.ENFORCER)),
    )]


runbook = Runbook("bounded-team-build", [
    (Stage("start"), Start()),
    *_rounds(1, ROUNDS),
    (Stage("more-rounds", gated=True), MoreRounds()),
    *_rounds(ROUNDS + 1, ROUNDS + MORE_ROUNDS),
    (Stage("accept"), Accept()),
], parameters=[*CONTRACT, WORK, STATE])
