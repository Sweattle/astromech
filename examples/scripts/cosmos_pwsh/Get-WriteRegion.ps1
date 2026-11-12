# Print the account's write region, without spaces, in lower case (westus).
# Used as the failover stage's check. Inputs: group, account.
$ErrorActionPreference = 'Stop'
$json = az cosmosdb show --resource-group $env:ASTROMECH_INPUT_GROUP `
    --name $env:ASTROMECH_INPUT_ACCOUNT --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$region = ($json | Out-String | ConvertFrom-Json).writeLocations[0].locationName
($region -replace ' ', '').ToLower()
