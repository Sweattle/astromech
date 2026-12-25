"""The Plan runbook: agree what the job is before anyone starts it.

    astromech run --store sqlite --runbook samples.cli.bounded_team.plan:runbook \\
        --run-id plan-1 --resource <the project> \\
        --parameter job=<a text file describing the job> \\
        --parameter repo=<the repo's full address> --parameter branch=<the branch to work from> \\
        --parameter "checks=<a command that tests the project>; <another>" \\
        --parameter tools=<the folder with the programs they use> \\
        --parameter work=<the agents' copy> --parameter state=<the state folder>

It gets the latest code, has the Planner write the contract, then stops for you to
read it. The repo, the branch and the checks go in the contract, so Build and
Release never ask for them. In a runbook set, keep them in a variable group.

Approve it, run the same command again, and the contract is locked:

    astromech approve --store sqlite --runbook samples.cli.bounded_team.plan:runbook \\
        --run-id plan-1 --stage lock-contract --by "<your name>"
"""

from __future__ import annotations

from astromech.models import Parameter, Stage
from astromech.runner import Runbook

from .contract import WriteContract
from .lock import LockContract
from .setupcheck import STATE, TOOLS, WORK, CheckSetup

runbook = Runbook("bounded-team-plan", [
    (Stage("check-setup"), CheckSetup()),
    (Stage("write-contract"), WriteContract()),
    (Stage("lock-contract", gated=True), LockContract()),
], parameters=[
    Parameter("job", "A text file that says what you want done, in your own words",
              required=True),
    Parameter("repo", "The full address of the project's repo, as you would clone it",
              required=True),
    Parameter("branch", "The branch to work from, which the pull request goes into",
              required=True),
    Parameter("checks", "The commands that test the project, with a ; between them",
              required=True),
    TOOLS, WORK, STATE,
])
