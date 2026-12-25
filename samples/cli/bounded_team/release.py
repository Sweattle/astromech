"""The Release runbook: is everything that was promised there? Then a pull request.

    astromech run --store sqlite --runbook samples.cli.bounded_team.release:runbook \\
        --run-id release-1 --resource astromech \\
        --input work=<the agents' copy> --input state=<the state folder> \\
        --input contract=<the locked contract> --input fingerprint=<its fingerprint> \\
        --input build=<the Build run's .build.json file> \\
        --input python=<a Python with the test tools, outside the agents' copy>

It stops for you to read <run id>.pr.md, which is exactly what will be made
public. Approve it, run the same command again, and the pull request is opened:

    astromech approve --store sqlite --runbook samples.cli.bounded_team.release:runbook \\
        --run-id release-1 --stage open-pr --by "<your name>"

It never merges.
"""

from __future__ import annotations

from astromech.models import Stage
from astromech.runner import Runbook

from .ship import Checklist, FinalChecks, Judge, OpenPullRequest, Prepare, Start

runbook = Runbook("bounded-team-release", [
    (Stage("start"), Start()),
    (Stage("checks"), FinalChecks()),
    (Stage("checklist"), Checklist()),
    (Stage("verdict"), Judge()),
    (Stage("prepare"), Prepare()),
    (Stage("open-pr", gated=True), OpenPullRequest()),
])
