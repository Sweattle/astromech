# Child-Runbook.ps1 - a runbook whose stages are other runbooks, in other
# languages, each run as its own Automation job.
#
# The Automation twin of the CLI sample samples/cli/child_runbook. Both start
# the same two child runbooks, which you publish in your Automation account
# first (they are in the children folder beside this file):
#
#   Astro-Child-Py     a Python 3.10 runbook      (children/astro_child.py)
#   Astro-Child-PS51   a PowerShell 5.1 runbook   (children/Astro-Child-PS51.ps1)
#
# This parent is a PowerShell 7.4 runbook. It cannot call a Python or a
# PowerShell 5.1 runbook inline, but New-AstroRunbookStage can start any
# runbook type as a separate job and wait for it, keeping every Astromech
# guarantee (gate, ledger, lease, audit, pin).
#
# Stages:
#   python-child  starts Astro-Child-Py and waits for it. Reversible.
#   ps51-child    starts Astro-Child-PS51 with a Message parameter. Gated and
#                 irreversible: it is started at most once, even if this job
#                 dies while the child runs.
#
# WHAT IT NEEDS
#   * The two child runbooks, published in the Automation account.
#   * The parent's managed identity may create and read jobs in that account
#     (the built-in Automation Job Operator role covers both).
#   * -AutomationAccountId: the account's resource id, or the
#     ASTROMECH_AUTOMATION_ACCOUNT_ID variable.
#
# A child that is still running when a stage's -MaxMinutes are used up does
# not stop: this job ends "paused", and the next job with the same run id
# finds the same child job and waits again.

param(
    # Names this piece of work. Pass the same value to every job of the run.
    [Parameter(Mandatory)][string]$RunId,
    # The Automation account that holds the two child runbooks.
    [string]$AutomationAccountId = $env:ASTROMECH_AUTOMATION_ACCOUNT_ID,
    # Passed to the PowerShell 5.1 child.
    [string]$Message = 'hello from the parent',
    # A Hybrid Runbook Worker group to run the children on. Leave it out to
    # run them in Azure.
    [string]$RunOn,
    # What the run is locked on. Any name will do for this sample.
    [string]$ResourceId = 'demo',
    # The storage account that holds Astromech's state.
    [string]$StorageAccount,
    # Who asked for the run (the pipeline passes the requester's name).
    [string]$StartedBy = 'automation',
    # For tests only: a ready-made context from New-AstroContext. Leave it out.
    [object]$Context
)

Import-Module Astromech.Automation

# Where Astromech keeps its state. The same managed identity signs the job
# requests to Azure Resource Manager.
if (-not $Context) { $Context = New-AstroContext -StorageAccount $StorageAccount }

# Settings both stages share. -RunOn is passed only when it is given.
$where = @{ AutomationAccountId = $AutomationAccountId }
if ($RunOn) { $where.RunOn = $RunOn }

$runbook = New-AstroRunbook -Name 'child-runbook' -Version '1.0.0' -Stages @(

    # Stage 1: a Python 3 runbook. Reversible (the default): if this job
    # cannot tell how the child went, the next one reconnects to the same
    # child job by its saved name before anything else.
    # Python runbooks read positional arguments (sys.argv), not named
    # parameters, so this child takes none.
    New-AstroRunbookStage -Id 'python-child' -Runbook 'Astro-Child-Py' -MaxMinutes 30 @where

    # Stage 2: a PowerShell 5.1 runbook, gated and irreversible. Its Message
    # parameter is worked out from the run's parameters when the job is created.
    New-AstroRunbookStage -Id 'ps51-child' -Gated -Irreversible -Runbook 'Astro-Child-PS51' -MaxMinutes 30 @where `
        -Parameters @{ Message = { $args[0].Parameters['message'] } }
)

# Run every stage that can run. The last output line starts with
# ASTROMECH_SUMMARY and holds the outcome as JSON for the pipeline to read.
Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Parameters @{ message = $Message } -StartedBy $StartedBy -Context $Context
