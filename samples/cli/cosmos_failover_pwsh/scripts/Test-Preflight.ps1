# Check that the account can fail over to the run's `region`. Read-only.
# Exits 1, before anything changes, if the account writes in more than one
# region (there is no single write region to move), is not in a Succeeded
# state, or has no replica in `region`. Parameters: group, account, region.
#
# Run by the `preflight` stage of samples/cli/cosmos_failover_pwsh/runbook.py. It only
# reads the account, so the Runner can always run it again safely.

# Stop on the first error, so a failure can't be silently skipped.
$ErrorActionPreference = 'Stop'

# Astromech hands each run parameter (--parameter group=...) to the script as an
# environment variable named ASTROMECH_PARAMETER_<NAME>. Stop early if one is missing.
foreach ($name in 'GROUP', 'ACCOUNT', 'REGION') {
    if (-not [Environment]::GetEnvironmentVariable("ASTROMECH_PARAMETER_$name")) {
        Write-Error "set the run parameter $($name.ToLower())=<...>"
    }
}

# Azure shows region names as "West US"; people often type "westus".
# Comparing them without spaces and in lower case treats both as the same.
function Format-Region([string] $Region) { ($Region -replace ' ', '').ToLower() }
$target = Format-Region $env:ASTROMECH_PARAMETER_REGION
$account = $env:ASTROMECH_PARAMETER_ACCOUNT

# `az cosmosdb show` returns the account as JSON: its regions (failoverPolicies),
# its write region (writeLocations) and its health (provisioningState).
# It reads only. A non-zero exit (not logged in, wrong name) fails the stage.
$json = az cosmosdb show --resource-group $env:ASTROMECH_PARAMETER_GROUP --name $account --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$found = $json | Out-String | ConvertFrom-Json

# failoverPolicies lists every region the account replicates to, with a
# priority. Priority 0 is the write region; the rest are the promotion order.
$regions = @($found.failoverPolicies | Sort-Object failoverPriority |
    ForEach-Object { Format-Region $_.locationName })
$current = Format-Region $found.writeLocations[0].locationName
"${account}: writes in $current; regions by priority: $($regions -join ', ')"

# Collect every reason the failover cannot go ahead, so one run reports them all.
$problems = @()
# A multi-write account already writes everywhere: there is no write region to move.
if ($found.enableMultipleWriteLocations) {
    $problems += 'the account writes in several regions; there is no write region to move'
}
# Don't start a failover while the account is busy with another change.
if ($found.provisioningState -ne 'Succeeded') {
    $problems += "the account is $($found.provisioningState), not Succeeded"
}
# The target must already hold a replica; a failover doesn't add regions.
if ($target -notin $regions) { $problems += "the account has no replica in $target" }
# Exit 1 fails the stage, so the run stops before anyone is asked to approve.
if ($problems) {
    $problems | ForEach-Object { [Console]::Error.WriteLine("preflight: $_") }
    exit 1
}
# Not a problem: the failover stage's check will see this and skip the work.
if ($current -eq $target) {
    "already writing in ${target}: the failover stage will have nothing to do"
} else {
    "ready to move writes from $current to $target"
}
