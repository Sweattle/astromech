# Set-Key.ps1 - set one key in the demo JSON file.
#
# Called by the "prepare" and "apply" stages of ../Script-Stages.ps1. The
# runbook hands it everything as parameters, so the script also runs on its
# own:  ./Set-Key.ps1 -Path demo.json -Key setting -Value on
param(
    # The JSON file to write. It is created if it is missing.
    [Parameter(Mandatory)][string]$Path,
    # The key to set.
    [Parameter(Mandatory)][string]$Key,
    # The value to give it.
    [Parameter(Mandatory)][string]$Value
)
# Stop on the first error, so a failed write fails the stage.
$ErrorActionPreference = 'Stop'

# Start from what the file holds now, so the other keys are kept.
$data = @{}
if (Test-Path -LiteralPath $Path) {
    $data = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json -AsHashtable
}
$data[$Key] = $Value
$data | ConvertTo-Json | Set-Content -LiteralPath $Path -Encoding utf8

# What the script prints becomes the stage's output in the job log and in the
# audit record.
"${Path}: $Key = $Value"
