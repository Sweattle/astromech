# Say whether the account is in the middle of a change: prints busy or idle.
# Used as the failover stage's busy check. Parameters: group, account.
#
# Why it exists: `az cosmosdb failover-priority-change` can run for a long
# time. If the worker dies while az is waiting, the next run finds the failover
# stage "started, never finished" and must not simply run it again. It runs
# this script instead. "busy" means Azure is still working on the account, so
# the run waits and looks again. "idle" means nothing is in flight, and the
# stage's check (Get-WriteRegion.ps1) then says whether the failover landed.
#
# This only reads. The last line it prints must be exactly busy or idle.
$ErrorActionPreference = 'Stop'
# Read-only: ask Azure for the account.
$json = az cosmosdb show --resource-group $env:ASTROMECH_PARAMETER_GROUP `
    --name $env:ASTROMECH_PARAMETER_ACCOUNT --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$state = ($json | Out-String | ConvertFrom-Json).provisioningState
# Show the state in the log, then give the answer on the last line.
"the account is $state"
# Succeeded, Failed and Canceled all mean Azure has stopped working on the
# account. Anything else (Updating, ...) is a change still in flight.
if ($state -in 'Succeeded', 'Failed', 'Canceled') { 'idle' } else { 'busy' }
