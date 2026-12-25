"""The Build runbook: up to three attempts at the job in a locked contract.

    astromech run --store sqlite --runbook samples.cli.bounded_team.build:runbook \\
        --run-id build-1 --resource astromech \\
        --parameter work=<the agents' copy> --parameter state=<the state folder> \\
        --parameter contract=<the locked contract> --parameter fingerprint=<its fingerprint> \\
        --parameter python=<a Python with the test tools, outside the agents' copy>

Copy the fingerprint from the contract you read, not from the log. Then a
contract that was changed while it waited for you is caught here.

It ends with the accepted code in the work copy, not committed. Nothing leaves
this computer.
"""

from __future__ import annotations

from astromech.models import Stage
from astromech.runner import Runbook, StageHandler

from .attempt import Accept, Checks, Code, Review, Start
from .roles import ATTEMPTS
from .runlog import Speaker


def _attempt(number: int) -> list[tuple[Stage, StageHandler]]:
    return [
        (Stage(f"code-{number}"), Code(number)),
        (Stage(f"checks-{number}"), Checks(number)),
        (Stage(f"enforcer-{number}"), Review(number, Speaker.ENFORCER)),
        (Stage(f"review-{number}"), Review(number, Speaker.CODE_REVIEWER)),
    ]


runbook = Runbook("bounded-team-build", [
    (Stage("start"), Start()),
    *(step for number in range(1, ATTEMPTS + 1) for step in _attempt(number)),
    (Stage("accept"), Accept()),
])
