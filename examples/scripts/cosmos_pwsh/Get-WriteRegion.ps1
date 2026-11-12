# Print the account's write region, without spaces, in lower case (westus).
# Used as the failover stage's check. Inputs: group, account.
#
# How a check works: the Runner runs this before Invoke-Failover.ps1 and
# compares the last line it prints with the stage's `want` (the run's `region`
# input, also written as "westus"). If they already match, the failover is
# skipped, so running the runbook twice never fails over twice. After the
# failover exits 0, the Runner runs this again, and the stage only passes if it
# now prints the target region.
$ErrorActionPreference = 'Stop'
# Read-only: ask Azure for the account.
$json = az cosmosdb show --resource-group $env:ASTROMECH_INPUT_GROUP `
    --name $env:ASTROMECH_INPUT_ACCOUNT --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
# writeLocations[0] is the region that takes writes.
$region = ($json | Out-String | ConvertFrom-Json).writeLocations[0].locationName
# Print it in the same "westus" form as `want`, so the two compare as plain text.
($region -replace ' ', '').ToLower()
