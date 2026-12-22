"""The Plan runbook: agree what the job is before anyone starts it.

    astromech run --store sqlite --runbook samples.cli.bounded_team.plan:runbook \\
        --run-id plan-1 --resource astromech \\
        --input work=<the agents' copy> --input state=<the state folder>

Still being built. So far it only checks the setup.
"""

from __future__ import annotations

from astromech.models import Stage
from astromech.runner import Runbook

from .setupcheck import CheckSetup

runbook = Runbook("bounded-team-plan", [
    (Stage("check-setup"), CheckSetup()),
])
