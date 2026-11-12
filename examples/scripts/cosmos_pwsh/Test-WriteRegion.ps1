# Check that the account writes in the run's `region` and is healthy. Read-only.
# Exits 1 if not. Inputs: group, account, region.
$ErrorActionPreference = 'Stop'
function Format-Region([string] $Region) { ($Region -replace ' ', '').ToLower() }
$target = Format-Region $env:ASTROMECH_INPUT_REGION
$account = $env:ASTROMECH_INPUT_ACCOUNT
$json = az cosmosdb show --resource-group $env:ASTROMECH_INPUT_GROUP --name $account --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$found = $json | Out-String | ConvertFrom-Json
$current = Format-Region $found.writeLocations[0].locationName
"${account}: writes in $current, $($found.provisioningState)"
if ($current -ne $target) {
    [Console]::Error.WriteLine("verify: $account writes in $current, not $target"); exit 1
}
if ($found.provisioningState -ne 'Succeeded') {
    [Console]::Error.WriteLine("verify: $account is $($found.provisioningState), not Succeeded"); exit 1
}
