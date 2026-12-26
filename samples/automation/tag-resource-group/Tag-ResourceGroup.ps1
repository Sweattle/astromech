# Tag-ResourceGroup.ps1 - a sample Azure Automation runbook that uses
# Astromech.Automation.
#
# The Automation twin of the CLI sample samples/cli/script_bash_az, with Az
# cmdlets in place of Bash and the Azure CLI (a cloud sandbox has neither).
#
# What it does: sets the "env" tag on a resource group, behind an approval
# gate. It is small on purpose: the point is the shape of a runbook, not the
# change it makes.
#
# How a run goes, with the calling Azure DevOps pipeline:
#   Job 1  the pipeline starts this runbook with a run id.
#          "show" runs. "tag" is gated and has no approval, so the job ends
#          with outcome "waiting-for-approval".
#   Gate   the pipeline waits on an ADO environment approval, then calls
#          Approve-AstroStage under the approver identity.
#   Job 2  the pipeline starts this runbook again with the SAME run id.
#          "show" is skipped (already done), "tag" runs, the run succeeds.
#
# Requirements in Azure: the Astromech.Automation module and Az.Resources in
# the Runtime Environment (PowerShell 7.4+), and a managed identity with
# access to the state storage account and to the resource group.

param(
    # Names this piece of work. Pass the same value to every job of the run.
    [Parameter(Mandatory)][string]$RunId,
    # The resource group's full id: /subscriptions/<id>/resourceGroups/<name>
    [Parameter(Mandatory)][string]$ResourceId,
    # The value to set the "env" tag to.
    [Parameter(Mandatory)][string]$Value,
    # The storage account that holds Astromech's state.
    [string]$StorageAccount,
    # Who asked for the run (the pipeline passes the requester's name).
    [string]$StartedBy = 'automation',
    # For tests only: a ready-made context from New-AstroContext. Leave it out.
    [object]$Context
)

Import-Module Astromech.Automation

# Sign in to Azure for the Az cmdlets the stages use. This is the Automation
# account's managed identity: no secrets anywhere. (Astromech's own storage
# calls sign in separately, with the same identity.)
Connect-AzAccount -Identity | Out-Null

# Where Astromech keeps the lease, the ledger, approvals and the audit trail.
if (-not $Context) { $Context = New-AstroContext -StorageAccount $StorageAccount }

$runbook = New-AstroRunbook -Name 'tag-group' -Version '1.0.0' -Stages @(

    # Stage 1: look, change nothing. Read-only stages are safe to repeat.
    New-AstroStage -Id 'show' -ReadOnly -Act {
        $group = Get-AzResourceGroup -Id $ResourceId
        "resource group $($group.ResourceGroupName) in $($group.Location)"
    }

    # Stage 2: the change. Gated: it needs an approval first. Irreversible:
    # once started it is never started again by itself.
    #   Observe says what the tag is now.
    #   Desired says what it should be. If it already is, Act is skipped.
    #   Act makes the change. Afterwards Observe is run again and must report
    #   the desired value, or the stage is marked failed.
    New-AstroStage -Id 'tag' -Gated -Irreversible -MaxMinutes 10 `
        -Observe { [string](Get-AzTag -ResourceId $ResourceId).Properties.TagsProperty['env'] } `
        -Desired { $Value } `
        -Act     { Update-AzTag -ResourceId $ResourceId -Tag @{ env = $Value } -Operation Merge | Out-Null }
)

# Run every stage that can run. The last output line starts with
# ASTROMECH_SUMMARY and holds the outcome as JSON for the pipeline to read.
Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Parameters @{ value = $Value } -StartedBy $StartedBy `
    -Context $Context
