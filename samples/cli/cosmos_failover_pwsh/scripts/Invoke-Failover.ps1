# Make the run's `region` the account's write region.
# Puts `region` first in the failover priorities and keeps the other regions in
# their current order. az waits for the failover to finish.
# Parameters: group, account, region.
#
# Run by the `failover` stage of samples/cli/cosmos_failover_pwsh/runbook.py, only after
# the run has been approved. Before it runs, the Runner runs Get-WriteRegion.ps1;
# if the account already writes in `region`, this script is not run at all.
#
# This is a planned failover (a priority change): Azure moves writes over
# cleanly while both regions are up. If the write region is down, Azure advises
# a forced failover instead, which this sample does not do.

# Stop on the first error.
$ErrorActionPreference = 'Stop'

# Run parameters arrive as ASTROMECH_PARAMETER_<NAME> environment variables.
foreach ($name in 'GROUP', 'ACCOUNT', 'REGION') {
    if (-not [Environment]::GetEnvironmentVariable("ASTROMECH_PARAMETER_$name")) {
        Write-Error "set the run parameter $($name.ToLower())=<...>"
    }
}
# "West US" and "westus" are the same region.
function Format-Region([string] $Region) { ($Region -replace ' ', '').ToLower() }
$target = Format-Region $env:ASTROMECH_PARAMETER_REGION
$account = $env:ASTROMECH_PARAMETER_ACCOUNT
# Splatted into each az call below (@where) so the account is named once.
$where = @('--resource-group', $env:ASTROMECH_PARAMETER_GROUP, '--name', $account)

# Read the regions now, not from the preflight: the run may have waited a long
# time for approval, and the regions may have changed since.
"reading the regions of $account"
$json =az cosmosdb show @where --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
# Keep the names as Azure spells them ("West US") for the az call.
$names = @(($json | Out-String | ConvertFrom-Json).failoverPolicies |
    Sort-Object failoverPriority | ForEach-Object { $_.locationName })
$first = @($names | Where-Object { (Format-Region $_) -eq $target })
if (-not $first) { Write-Error "the account has no replica in $target" }
# The new order: the target first (priority 0, the write region), then every
# other region in its old order. Azure needs every region listed.
$order = @($first[0]) + @($names | Where-Object { (Format-Region $_) -ne $target })

"failing $account over to $($first[0]): $($order -join ', ')"
# Build the "Region=priority" pairs that failover-priority-change takes.
$policies = for ($i = 0; $i -lt $order.Count; $i++) { "$($order[$i])=$i" }
# Giving the target priority 0 makes it the write region. az waits for Azure
# to finish, so exit code 0 means the failover is done. That can take many
# minutes with nothing printed, so say so; Astromech adds a "still running"
# line to the log every 30 seconds while az is quiet.
"waiting for Azure to finish the failover (this can take a while)"
az cosmosdb failover-priority-change @where --failover-policies @policies --output none
# Pass az's exit code on, so a failed failover fails the stage with that code.
if ($LASTEXITCODE) { exit $LASTEXITCODE }
# The Runner now runs Get-WriteRegion.ps1 again; it must print the target
# region, or the stage fails even though az exited 0.
"$account now writes in $($first[0]) (run $env:ASTROMECH_RUN_ID)"
