# Print KEY from the demo JSON file, or "unset". Used as a stage's check.
param([Parameter(Mandatory)] [string] $Key)
$ErrorActionPreference = 'Stop'
$path = if ($env:ASTROMECH_INPUT_PATH) { $env:ASTROMECH_INPUT_PATH } else { 'script-demo.json' }
$value = $null
if (Test-Path $path) { $value = (Get-Content $path -Raw | ConvertFrom-Json).$Key }
if ($null -eq $value) { 'unset' } else { "$value" }
