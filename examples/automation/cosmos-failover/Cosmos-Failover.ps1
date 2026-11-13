# Cosmos-Failover.ps1 - planned failover of a Cosmos DB account's write region.
#
# The Automation twin of the CLI samples examples/cli/cosmos_failover_*. It
# moves the write region of a single-write-region Azure Cosmos DB account to
# another region the account already replicates to.
#
# This is a PLANNED failover (a failover priority change), for a drill or a
# move, while both regions are up. If the write region itself is down, Azure
# advises a forced failover instead. This sample does not do that.
#
# WHAT IS DIFFERENT FROM THE CLI SAMPLES
#   The CLI runs `az cosmosdb failover-priority-change` and sits waiting for
#   up to an hour inside one stage. A cloud Automation job is stopped at three
#   hours, and a stage that is cut off mid-wait leaves an irreversible step
#   "outcome unknown". So the work is split in two:
#     start-failover  asks Azure to begin, and returns as soon as Azure says
#                     "accepted". Seconds, not minutes.
#     wait-failover   only reads. It polls until the account writes in the new
#                     region. If time runs out it stops cleanly, and the next
#                     job (same -RunId) carries on waiting.
#   There is no az here either. A cloud sandbox has no Azure CLI, so the
#   stages call Azure Resource Manager with Invoke-AzRestMethod.
#
# Stages:
#   preflight       read-only. Fails the run, before anyone is asked to
#                   approve, if the failover cannot work.
#   start-failover  gated and irreversible. Starts the failover.
#   wait-failover   read-only. Waits for Azure to finish.
#   verify          read-only. A fresh look: right region, healthy account.
#
# Requirements in Azure: the Astromech.Automation module and Az.Accounts in
# the Runtime Environment (PowerShell 7.4+), and a managed identity that can
# read the account and run its failoverPriorityChange action (for example the
# "DocumentDB Account Contributor" role), plus access to the state storage.
#
# NOT PROVEN: like the rest of Astromech.Automation, this has only run against
# a stand-in for Azure in the tests, never against a real Cosmos DB account.

param(
    # Names this piece of work. Pass the same value to every job of the run.
    [Parameter(Mandatory)][string]$RunId,
    # The account's full id:
    # /subscriptions/<id>/resourceGroups/<group>/providers/Microsoft.DocumentDB/databaseAccounts/<name>
    [Parameter(Mandatory)][string]$ResourceId,
    # The region to write in after the failover. It must already hold a copy
    # of the data. "West US" and "westus" both work.
    [Parameter(Mandatory)][string]$Region,
    # The storage account that holds Astromech's state.
    [string]$StorageAccount,
    # The longest one job waits for the failover to finish. A job that runs
    # out of time stops cleanly, and the next job waits again.
    [ValidateRange(1, 160)][int]$WaitMinutes = 120,
    # Seconds between looks at the account while waiting.
    [ValidateRange(0, 600)][int]$PollSeconds = 30,
    # Who asked for the run (the pipeline passes the requester's name).
    [string]$StartedBy = 'automation',
    # For tests only: a ready-made context from New-AstroContext. Leave it out.
    [object]$Context
)

Import-Module Astromech.Automation

# Sign in to Azure for Invoke-AzRestMethod. This is the Automation account's
# managed identity: no secrets anywhere. (Astromech's own storage calls sign
# in separately, with the same identity.)
Connect-AzAccount -Identity | Out-Null

if (-not $Context) { $Context = New-AstroContext -StorageAccount $StorageAccount }

# The Cosmos DB resource provider's API version, used on every call below.
$apiVersion = '2024-11-15'

# Azure shows region names as "West US"; people often type "westus".
# Comparing them without spaces and in lower case treats both as the same.
function Format-Region([string]$Name) { ($Name -replace ' ', '').ToLower() }
$target = Format-Region $Region

# Read the account from Azure Resource Manager. Returns its "properties":
# failoverPolicies (every region with a priority; 0 is the write region),
# writeLocations, enableMultipleWriteLocations and provisioningState.
# A GET changes nothing, so every stage may call this freely.
function Get-CosmosAccount {
    $response = Invoke-AzRestMethod -Method GET -Path "${ResourceId}?api-version=$apiVersion"
    if ($response.StatusCode -ne 200) {
        throw "could not read the account (HTTP $($response.StatusCode)): $($response.Content)"
    }
    return ($response.Content | ConvertFrom-Json).properties
}

# The account's write region, as "westus". Stages use this as Observe.
function Get-WriteRegion { Format-Region (Get-CosmosAccount).writeLocations[0].locationName }

$runbook = New-AstroRunbook -Name 'cosmos-failover' -Version '1.0.0' -Stages @(

    # Stage 1: preflight. Read-only, so it is always safe to run again. An
    # error here stops the run BEFORE the approval gate, so nobody is asked
    # to approve a failover that cannot work.
    New-AstroStage -Id 'preflight' -ReadOnly -Act {
        $account = Get-CosmosAccount
        $regions = @($account.failoverPolicies | Sort-Object failoverPriority |
            ForEach-Object { Format-Region $_.locationName })
        $current = Format-Region $account.writeLocations[0].locationName
        "writes in $current; regions by priority: $($regions -join ', ')"

        # Collect every reason the failover cannot go ahead, so one job
        # reports them all.
        $problems = @()
        # A multi-write account already writes everywhere: nothing to move.
        if ($account.enableMultipleWriteLocations) {
            $problems += 'the account writes in several regions; there is no write region to move'
        }
        # Do not start a failover while the account is busy with another change.
        if ($account.provisioningState -ne 'Succeeded') {
            $problems += "the account is $($account.provisioningState), not Succeeded"
        }
        # The target must already hold a replica; a failover does not add regions.
        if ($target -notin $regions) { $problems += "the account has no replica in $target" }
        # Stop-AstroStage -Rejected marks the stage "failed" with this reason.
        # (A plain throw would mean "outcome unknown", which is the wrong
        # thing to say about a check that gave a clear answer.)
        if ($problems) { Stop-AstroStage -Rejected "preflight: $($problems -join '; ')" }

        # Not a problem: the next stage will see this and start nothing.
        if ($current -eq $target) { "already writing in ${target}: there will be nothing to start" }
        else { "ready to move writes from $current to $target" }
    }

    # Stage 2: start the failover, behind the approval gate.
    #   -Gated         the first job stops here until Approve-AstroStage.
    #   -Irreversible  it moves live traffic. If the job dies part way, the
    #                  stage is never started again by itself: the run ends
    #                  "indeterminate" and a person checks the account.
    #   -MaxMinutes 10 it only sends one request, so it is quick.
    # It has no Observe/Desired on purpose. Those would be checked right
    # after Act, when the failover has only just begun and the write region
    # has not moved yet, and the stage would be marked failed. "Has it
    # finished?" is the next stage's job. Being already in the target region
    # is handled inside Act instead.
    New-AstroStage -Id 'start-failover' -Gated -Irreversible -MaxMinutes 10 -Act {
        # Read the regions now, not from the preflight: the run may have
        # waited a long time for approval, and they may have changed.
        $account = Get-CosmosAccount
        $names = @($account.failoverPolicies | Sort-Object failoverPriority | ForEach-Object { $_.locationName })
        if ((Format-Region $account.writeLocations[0].locationName) -eq $target) {
            return "already writing in ${target}: nothing to start"
        }
        # Keep the name as Azure spells it ("West US") for the request.
        $first = @($names | Where-Object { (Format-Region $_) -eq $target })
        # Nothing has been sent yet, so say "refused", not "outcome unknown".
        if (-not $first) { Stop-AstroStage -Rejected "the account has no replica in $target" }

        # The new order: the target first (priority 0, the write region), then
        # every other region in its old order. Azure needs every region listed.
        $order = @($first[0]) + @($names | Where-Object { (Format-Region $_) -ne $target })
        $policies = for ($i = 0; $i -lt $order.Count; $i++) {
            @{ locationName = $order[$i]; failoverPriority = $i }
        }
        $body = @{ failoverPolicies = @($policies) } | ConvertTo-Json -Depth 5

        "asking Azure to fail over to $($first[0]): $($order -join ', ')"
        # POST .../failoverPriorityChange starts the failover. Azure answers
        # straight away (202 Accepted) and does the work in the background.
        $response = Invoke-AzRestMethod -Method POST -Payload $body `
            -Path "$ResourceId/failoverPriorityChange?api-version=$apiVersion"

        # Tell Astromech what kind of answer it was, so it knows what is safe:
        switch ($response.StatusCode) {
            # Accepted: the failover is under way.
            { $_ -in 200, 202, 204 } { return "Azure accepted the failover (HTTP $_)" }
            # Throttled: nothing was started. The next job simply tries again.
            429 { Stop-AstroStage -NotStarted "Azure is throttling requests (HTTP 429); nothing was started" }
            # Any other 4xx: Azure definitely refused. The stage is marked failed.
            { $_ -ge 400 -and $_ -lt 500 } { Stop-AstroStage -Rejected "Azure refused the failover (HTTP $_): $($response.Content)" }
            # A 5xx or anything else: it may or may not have started. Throwing
            # leaves the stage "outcome unknown" for a person to check.
            default { throw "unexpected answer from Azure (HTTP $_): $($response.Content)" }
        }
    }

    # Stage 3: wait for Azure to finish. Read-only: it only looks, so it can
    # be run again as often as needed, across as many jobs as it takes.
    #   Observe/Desired  if the account already writes in the target region,
    #                    Act (the waiting) is skipped. After Act, Observe must
    #                    report the target region or the stage fails.
    #   -MaxMinutes      the wait plus a little slack. A job will not start
    #                    this stage with less than that left of its budget:
    #                    it ends "paused" instead, and the next job waits.
    New-AstroStage -Id 'wait-failover' -ReadOnly -MaxMinutes ($WaitMinutes + 5) `
        -Observe { Get-WriteRegion } `
        -Desired { $target } `
        -Act {
            # Each stage block is given the stage context as its one argument.
            param($stage)
            # How many looks fit in the wait. (At -PollSeconds 0 the tests
            # take one look per "second" without sleeping.)
            $looks = [math]::Max(1, [int]($WaitMinutes * 60 / [math]::Max($PollSeconds, 1)))
            for ($look = 1; $look -le $looks; $look++) {
                # Check we still hold the lease before each look, so a job
                # that lost it stops instead of waiting on.
                $stage.EnsureLease()
                $account = Get-CosmosAccount
                $current = Format-Region $account.writeLocations[0].locationName
                # Done when writes have moved AND the account has settled.
                if ($current -eq $target -and $account.provisioningState -eq 'Succeeded') {
                    return "the account now writes in $target (look $look)"
                }
                Start-Sleep -Seconds $PollSeconds
            }
            # Out of time, and nothing was changed by waiting. -NotStarted
            # puts the stage back to "intended", so a new job with the same
            # run id simply waits again.
            Stop-AstroStage -NotStarted "the failover has not finished after $WaitMinutes minutes; start another job with the same run id to keep waiting"
        }

    # Stage 4: verify. Read-only: an independent look after the failover, so
    # the run only succeeds if Azure reports the new write region and a
    # healthy (Succeeded) account.
    New-AstroStage -Id 'verify' -ReadOnly -Act {
        $account = Get-CosmosAccount
        $current = Format-Region $account.writeLocations[0].locationName
        # A clear "no" is reported with -Rejected, as in the preflight.
        if ($current -ne $target) { Stop-AstroStage -Rejected "verify: the account writes in $current, not $target" }
        if ($account.provisioningState -ne 'Succeeded') {
            Stop-AstroStage -Rejected "verify: the account is $($account.provisioningState), not Succeeded"
        }
        "verified: writes in $target and the account is Succeeded"
    }
)

# Run every stage that can run. The last output line starts with
# ASTROMECH_SUMMARY and holds the outcome as JSON for the pipeline to read.
# The region is saved as a run input, so a later job with the same run id and
# a different region is refused. To fail back, start a NEW run id with the
# old region as -Region.
Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Inputs @{ region = $target } -StartedBy $StartedBy -Context $Context
