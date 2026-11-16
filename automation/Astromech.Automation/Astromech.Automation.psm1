# Astromech.Automation - root module.
#
# What this file does: loads every script under Private/ and Public/, then
# exports only the public commands. Runbook authors call the public commands;
# the private ones are the safety machinery (lease, ledger, audit and so on).
#
# Why a folder of small files: each safety piece can be read and tested alone,
# the same way the Python CLI splits them into modules.

# Any error inside the module stops the command. A safety layer must never
# carry on after a storage call quietly failed.
$ErrorActionPreference = 'Stop'

# The module's own version. It is written into every audit record and is part
# of the runbook fingerprint, so a run notices if the module changed under it.
$script:AstroVersion = '0.1.0'

# Load the private helpers first, then the public commands (order between
# files does not matter: they only define functions).
foreach ($folder in 'Private', 'Public') {
    foreach ($file in Get-ChildItem -Path (Join-Path $PSScriptRoot $folder) -Filter '*.ps1' | Sort-Object Name) {
        . $file.FullName
    }
}

# The commands a runbook author (or an approver, or an operator) may call.
Export-ModuleMember -Function @(
    'New-AstroContext'
    'Initialize-AstroStorage'
    'New-AstroStage'
    'New-AstroRunbookStage'
    'New-AstroScriptStage'
    'New-AstroRunbook'
    'Invoke-AstroRunbook'
    'Stop-AstroStage'
    'Save-AstroOperation'
    'Approve-AstroStage'
    'Approve-AstroRepin'
    'Reset-AstroStage'
    'Get-AstroRunStatus'
    'Get-AstroAudit'
    'Test-AstroAudit'
)
