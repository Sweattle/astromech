# Check that the account writes in the run's `region` and is healthy. Read-only.
# Exits 1 if not. Parameters: group, account, region.
#
# Run by the `verify` stage of samples/cli/cosmos_failover_pwsh/runbook.py, after the
# failover. The failover stage already checked the write region; this also
# checks that the account settled back into a healthy state, and gives the run
# a separate, read-only record of the end result.
$ErrorActionPreference = 'Stop'
# "West US" and "westus" are the same region.
function Format-Region([string] $Region) { ($Region -replace ' ', '').ToLower() }
$target = Format-Region $env:ASTROMECH_PARAMETER_REGION
$account = $env:ASTROMECH_PARAMETER_ACCOUNT
# Read-only: a fresh look at the account after the failover.
$json = az cosmosdb show --resource-group $env:ASTROMECH_PARAMETER_GROUP --name $account --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$found = $json | Out-String | ConvertFrom-Json
$current = Format-Region $found.writeLocations[0].locationName
# This line goes on the stage's audit record as the evidence of the end state.
"${account}: writes in $current, $($found.provisioningState)"
# Writes go to the wrong region: fail the stage.
if ($current -ne $target) {
    [Console]::Error.WriteLine("verify: $account writes in $current, not $target"); exit 1
}
# The account is still busy or unhealthy: fail the stage.
if ($found.provisioningState -ne 'Succeeded') {
    [Console]::Error.WriteLine("verify: $account is $($found.provisioningState), not Succeeded"); exit 1
}
