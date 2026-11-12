# Make the run's `region` the account's write region.
# Puts `region` first in the failover priorities and keeps the other regions in
# their current order. az waits for the failover to finish.
# Inputs: group, account, region.
$ErrorActionPreference = 'Stop'
foreach ($name in 'GROUP', 'ACCOUNT', 'REGION') {
    if (-not [Environment]::GetEnvironmentVariable("ASTROMECH_INPUT_$name")) {
        Write-Error "set the run input $($name.ToLower())=<...>"
    }
}
function Format-Region([string] $Region) { ($Region -replace ' ', '').ToLower() }
$target = Format-Region $env:ASTROMECH_INPUT_REGION
$account = $env:ASTROMECH_INPUT_ACCOUNT
$where = @('--resource-group', $env:ASTROMECH_INPUT_GROUP, '--name', $account)

$json = az cosmosdb show @where --output json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$names = @(($json | Out-String | ConvertFrom-Json).failoverPolicies |
    Sort-Object failoverPriority | ForEach-Object { $_.locationName })
$first = @($names | Where-Object { (Format-Region $_) -eq $target })
if (-not $first) { Write-Error "the account has no replica in $target" }
$order = @($first[0]) + @($names | Where-Object { (Format-Region $_) -ne $target })

"failing $account over to $($first[0]): $($order -join ', ')"
$policies = for ($i = 0; $i -lt $order.Count; $i++) { "$($order[$i])=$i" }
az cosmosdb failover-priority-change @where --failover-policies @policies --output none
if ($LASTEXITCODE) { exit $LASTEXITCODE }
"$account now writes in $($first[0]) (run $env:ASTROMECH_RUN_ID)"
