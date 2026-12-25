"""The Plan runbook: agree what the job is before anyone starts it.

    astromech run --store sqlite --runbook samples.cli.bounded_team.plan:runbook \\
        --run-id plan-1 --resource astromech \\
        --parameter work=<the agents' copy> --parameter state=<the state folder> \\
        --parameter job=<a text file describing the job>

It checks the setup, has the Planner write the contract, then stops for you to
read it. Approve it, run the same command again, and the contract is locked:

    astromech approve --store sqlite --runbook samples.cli.bounded_team.plan:runbook \\
        --run-id plan-1 --stage lock-contract --by "<your name>"
"""

from __future__ import annotations

from astromech.models import Stage
from astromech.runner import Runbook

from .contract import WriteContract
from .lock import LockContract
from .setupcheck import CheckSetup

runbook = Runbook("bounded-team-plan", [
    (Stage("check-setup"), CheckSetup()),
    (Stage("write-contract"), WriteContract()),
    (Stage("lock-contract", gated=True), LockContract()),
])
