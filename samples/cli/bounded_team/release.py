"""The Release runbook: is everything that was promised there? Then a pull request,
and the merge.

    astromech run --store sqlite --runbook samples.cli.bounded_team.release:runbook \\
        --run-id release-1 --resource <the project> \\
        --parameter work=<the agents' copy> --parameter state=<the state folder> \\
        --parameter contract=<the locked contract> --parameter fingerprint=<its fingerprint> \\
        --parameter build=<the Build run's .build.json file>

It stops for you to read <run id>.pr.md, which is exactly what will be made
public. The project can be on GitHub (sign in with `gh auth login`) or on Azure
DevOps (`az login`). Approve it, run the same command again, and the pull request is opened:

    astromech approve --store sqlite --runbook samples.cli.bounded_team.release:runbook \\
        --run-id release-1 --stage open-pr --by "<your name>"

Then it stops once more, and approving `merge` merges the pull request. You can
approve while the host's checks are still running: run the same command again, and it
waits for them. It only merges the commit you approved, and only if they pass.
"""

from __future__ import annotations

from astromech.models import Parameter, Stage
from astromech.runner import Runbook

from .build import CONTRACT
from .setupcheck import STATE, WORK
from .ship import Checklist, Judge, MergePullRequest, OpenPullRequest, Prepare, Start

runbook = Runbook("bounded-team-release", [
    (Stage("start"), Start()),
    (Stage("checklist"), Checklist()),
    (Stage("verdict"), Judge()),
    (Stage("prepare"), Prepare()),
    (Stage("open-pr", gated=True), OpenPullRequest()),
    (Stage("merge", gated=True), MergePullRequest()),
], parameters=[
    Parameter("build", "What Build did: the .build.json file it wrote", required=True),
    *CONTRACT, WORK, STATE,
])
