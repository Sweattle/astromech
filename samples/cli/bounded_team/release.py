"""The Release runbook: is everything that was promised there? Then a pull request.

    astromech run --store sqlite --runbook samples.cli.bounded_team.release:runbook \\
        --run-id release-1 --resource <the project> \\
        --parameter work=<the agents' copy> --parameter state=<the state folder> \\
        --parameter contract=<the locked contract> --parameter fingerprint=<its fingerprint> \\
        --parameter build=<the Build run's .build.json file> \\
        --parameter tools=<the folder with the programs the checks use>

It stops for you to read <run id>.pr.md, which is exactly what will be made
public. The project can be on GitHub (sign in with `gh auth login`) or on Azure
DevOps (`az login`). Approve it, run the same command again, and the pull request is opened:

    astromech approve --store sqlite --runbook samples.cli.bounded_team.release:runbook \\
        --run-id release-1 --stage open-pr --by "<your name>"

It never merges.
"""

from __future__ import annotations

from astromech.models import Parameter, Stage
from astromech.runner import Runbook

from .build import CONTRACT
from .setupcheck import STATE, TOOLS, WORK
from .ship import Checklist, FinalChecks, Judge, OpenPullRequest, Prepare, Start

runbook = Runbook("bounded-team-release", [
    (Stage("start"), Start()),
    (Stage("checks"), FinalChecks()),
    (Stage("checklist"), Checklist()),
    (Stage("verdict"), Judge()),
    (Stage("prepare"), Prepare()),
    (Stage("open-pr", gated=True), OpenPullRequest()),
], parameters=[
    Parameter("build", "What Build did: the .build.json file it wrote", required=True),
    *CONTRACT, TOOLS, WORK, STATE,
])
