"""Sample: stages that are other Azure Automation runbooks, in other languages.

The CLI twin of samples/automation/child-runbook. Each stage starts a runbook
in an Automation account as its own job and waits for it to end (see
`astromech.automation_jobs`). Publish the two child runbooks first; they are
in samples/automation/child-runbook/children:

    Astro-Child-Py     a Python 3.10 runbook      (astro_child.py)
    Astro-Child-PS51   a PowerShell 5.1 runbook   (Astro-Child-PS51.ps1)

Then, with ASTROMECH_AUTOMATION_ACCOUNT_ID set to the account's resource id:

    astromech run --runbook samples.cli.child_runbook:runbook --run-id child-1 \\
        --resource demo --parameter message="hello from the parent"

`ps51-child` is irreversible and gated: the first run stops there (exit 2)
until `astromech approve --stage ps51-child` records an approval.

The identity Astromech signs in with (the managed identity, by default) must
be able to create and read jobs in the account: the built-in Automation Job
Operator role covers both. A child still running when the run's wait is used
up does not stop: the run ends paused, and running the same run id again
finds the same child job and waits again.
"""

from __future__ import annotations

from astromech.automation_jobs import AutomationRunbookStage
from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import from_parameter

runbook = Runbook("child-runbook", [
    # A Python 3 runbook. Reversible (the default): if a run cannot tell how
    # the child went, the next run reconnects to the same child job by its
    # saved name. Python runbooks read positional arguments (sys.argv), not
    # named parameters, so this child takes none.
    (Stage("python-child"),
     AutomationRunbookStage("Astro-Child-Py")),
    # A PowerShell 5.1 runbook, gated and irreversible: started at most once.
    # Its Message parameter is the run's "message" parameter.
    (Stage("ps51-child", Reversibility.IRREVERSIBLE, gated=True),
     AutomationRunbookStage("Astro-Child-PS51",
                            parameters={"Message": from_parameter("message", "hello")})),
], version="1.0.0")
