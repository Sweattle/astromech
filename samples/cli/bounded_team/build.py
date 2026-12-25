"""The Build runbook: does the job in a locked contract, round by round.

    astromech run --store sqlite --runbook samples.cli.bounded_team.build:runbook \\
        --run-id build-1 --resource <the project> \\
        --parameter work=<the agents' copy> --parameter state=<the state folder> \\
        --parameter contract=<the locked contract> --parameter fingerprint=<its fingerprint>

The fingerprint is what Plan recorded when the contract was approved, so a
contract that was changed since is caught here. In a runbook set, it is
$(Plan.fingerprint). The repo and the branch are in the contract.

A problem a reviewer finds goes straight back to the Coder. Each reviewer's first
look is free, and every later one that finds a problem is a strike. At three
strikes Build stops at `round-2` and asks the owner. A yes gives it one more round.

It writes code and has it reviewed. It never runs that code or the project's
tests: those run where the pull request is opened.

It ends with the accepted code in the work copy, not committed. Nothing leaves
this computer.
"""

from __future__ import annotations

from string import ascii_lowercase

from astromech.models import Parameter, Stage
from astromech.runner import Runbook, StageHandler

from .attempt import Accept, AgreedFiles, Code, Review, SecondRound, Start
from .roles import STRIKES, TRIES
from .runlog import Speaker
from .setupcheck import STATE, WORK


# What was agreed, for Build and Release.
CONTRACT = (
    Parameter("contract", "The approved spec: the .locked.json file Plan wrote", required=True),
    Parameter("fingerprint", "The approved spec's fingerprint, which Plan recorded",
              required=True),
)


def _round(number: int) -> list[tuple[Stage, StageHandler]]:
    """Every go a round could need: a set of stages for each strike, and more of the
    same for fixes that cost no strike. Those share the set's lights on the panel."""
    says, prefix = f"Round {number}", "" if number == 1 else f"r{number}-"
    slot = sum(STRIKES * tries for tries in TRIES[:number - 1])
    steps: list[tuple[Stage, StageHandler]] = []
    for at in range(1, STRIKES + 1):
        for extra in ascii_lowercase[:TRIES[number - 1]]:
            slot += 1
            again = "" if extra == "a" else extra
            handlers: tuple[tuple[str, StageHandler], ...] = (
                ("code", Code(slot, at - 1)),
                ("files", AgreedFiles(slot)),
                ("enforcer", Review(slot, Speaker.ENFORCER)),
                ("review", Review(slot, Speaker.CODE_REVIEWER)),
            )
            steps += [(Stage(f"{prefix}{name}-{at}{again}", light=f"{name}-{at}",
                             light_says=says), handler) for name, handler in handlers]
    return steps


runbook = Runbook("bounded-team-build", [
    (Stage("start"), Start()),
    *_round(1),
    # It asks on the first light of the round that a yes starts.
    (Stage("round-2", gated=True, light="code-1", light_says="Round 2"), SecondRound()),
    *_round(2),
    (Stage("accept"), Accept()),
], parameters=[*CONTRACT, WORK, STATE])
