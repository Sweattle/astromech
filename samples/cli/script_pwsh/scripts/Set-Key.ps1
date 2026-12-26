# Set KEY in the demo JSON file to VALUE (or to the run's `value` parameter).
#   pwsh -File Set-Key.ps1 KEY [VALUE]
# The file is the run's `path` parameter (default script-demo.json).
param(
    [Parameter(Mandatory)] [string] $Key,
    [string] $Value = $(if ($env:ASTROMECH_PARAMETER_VALUE) { $env:ASTROMECH_PARAMETER_VALUE } else { 'on' })
)
$ErrorActionPreference = 'Stop'
$path = if ($env:ASTROMECH_PARAMETER_PATH) { $env:ASTROMECH_PARAMETER_PATH } else { 'script-demo.json' }

$data = [ordered]@{}
if (Test-Path $path) {
    (Get-Content $path -Raw | ConvertFrom-Json).PSObject.Properties |
        ForEach-Object { $data[$_.Name] = $_.Value }
}
$data[$Key] = $Value
$data | ConvertTo-Json | Set-Content -Path $path -Encoding utf8
Write-Output "${path}: $Key = $Value (run $env:ASTROMECH_RUN_ID)"
