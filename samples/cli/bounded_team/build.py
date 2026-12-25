"""The Build runbook: up to three attempts at the job in a locked contract.

    astromech run --store sqlite --runbook samples.cli.bounded_team.build:runbook \\
        --run-id build-1 --resource <the project> \\
        --parameter work=<the agents' copy> --parameter state=<the state folder> \\
        --parameter contract=<the locked contract> --parameter fingerprint=<its fingerprint>

The fingerprint is what Plan recorded when the contract was approved, so a
contract that was changed since is caught here. In a runbook set, it is
$(Plan.fingerprint). The repo and the branch are in the contract.

It writes code and has it reviewed. It never runs that code or the project's
tests: those run where the pull request is opened.

It ends with the accepted code in the work copy, not committed. Nothing leaves
this computer.
"""

from __future__ import annotations

from astromech.models import Parameter, Stage
from astromech.runner import Runbook, StageHandler

from .attempt import Accept, AgreedFiles, Code, Review, Start
from .roles import ATTEMPTS
from .runlog import Speaker
from .setupcheck import STATE, WORK


# What was agreed, for Build and Release.
CONTRACT = (
    Parameter("contract", "The approved spec: the .locked.json file Plan wrote", required=True),
    Parameter("fingerprint", "The approved spec's fingerprint, which Plan recorded",
              required=True),
)


def _attempt(number: int) -> list[tuple[Stage, StageHandler]]:
    return [
        (Stage(f"code-{number}"), Code(number)),
        (Stage(f"files-{number}"), AgreedFiles(number)),
        (Stage(f"enforcer-{number}"), Review(number, Speaker.ENFORCER)),
        (Stage(f"review-{number}"), Review(number, Speaker.CODE_REVIEWER)),
    ]


runbook = Runbook("bounded-team-build", [
    (Stage("start"), Start()),
    *(step for number in range(1, ATTEMPTS + 1) for step in _attempt(number)),
    (Stage("accept"), Accept()),
], parameters=[*CONTRACT, WORK, STATE])
