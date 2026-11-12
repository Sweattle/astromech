# Check that the account can fail over to the run's `region`. Read-only.
# Exits 1, before anything changes, if the account writes in more than one
# region (there is no single write region to move), is not in a Succeeded
# state, or has no replica in `region`. Inputs: group, account, region.
$ErrorActionPreference = 'Stop'
foreach ($name in 'GROUP', 'ACCOUNT', 'REGION') {
    if (-not [Environment]::GetEnvironmentVariable("ASTROMECH_INPUT_$name")) {
        Write-Error "set the run input $($name.ToLower())=<...>"
    }
}
function Format-Region([string] $Region) { ($Region -replace ' ', '').ToLower() }
$target = Format-Region $env:ASTROMECH_INPUT_REGION
$account = $env:ASTROMECH_INPUT_ACCOUNT

$json = az cosmosdb show --resource-group $env:ASTROMECH_INPUT_GROUP --name $account --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$found = $json | Out-String | ConvertFrom-Json
$regions = @($found.failoverPolicies | Sort-Object failoverPriority |
    ForEach-Object { Format-Region $_.locationName })
$current = Format-Region $found.writeLocations[0].locationName
"${account}: writes in $current; regions by priority: $($regions -join ', ')"

$problems = @()
if ($found.enableMultipleWriteLocations) {
    $problems += 'the account writes in several regions; there is no write region to move'
}
if ($found.provisioningState -ne 'Succeeded') {
    $problems += "the account is $($found.provisioningState), not Succeeded"
}
if ($target -notin $regions) { $problems += "the account has no replica in $target" }
if ($problems) {
    $problems | ForEach-Object { [Console]::Error.WriteLine("preflight: $_") }
    exit 1
}
if ($current -eq $target) {
    "already writing in ${target}: the failover stage will have nothing to do"
} else {
    "ready to move writes from $current to $target"
}
