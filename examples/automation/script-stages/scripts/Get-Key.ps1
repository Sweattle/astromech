# Get-Key.ps1 - print one key from the demo JSON file, or "unset".
#
# Called by ../Script-Stages.ps1 as the "apply" stage's Observe (what is the
# value now?) and as the whole of the "verify" stage. It only reads.
param(
    # The JSON file to read.
    [Parameter(Mandatory)][string]$Path,
    # The key to print.
    [Parameter(Mandatory)][string]$Key
)
# Stop on the first error, so an unreadable file fails the stage.
$ErrorActionPreference = 'Stop'

$value = $null
if (Test-Path -LiteralPath $Path) {
    $value = (Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json -AsHashtable)[$Key]
}
# One line of text: the runbook compares it with the value it wants.
if ($null -eq $value) { 'unset' } else { "$value" }
