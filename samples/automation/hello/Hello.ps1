# Hello.ps1 - the smallest Astromech.Automation runbook.
#
# The Automation twin of the CLI sample samples/cli/hello. It "deploys" a
# setting by writing keys into a JSON file, so it needs no Azure resource and
# no Az module: the point is the shape of a runbook, not the change it makes.
#
# Stages (the same three as the CLI sample):
#   prepare  sets "prepared" to "yes".
#   apply    sets "setting" to -Value. Gated and irreversible.
#   verify   sets "verified" to "yes".
#
# How a run goes:
#   Job 1  "prepare" runs, then the job stops at "apply" with outcome
#          "waiting-for-approval".
#   Gate   an approver runs Approve-AstroStage for stage "apply".
#   Job 2  the same -RunId again: "prepare" is skipped, "apply" and "verify"
#          run, and the run succeeds.
#
# Where the file lives: in a cloud sandbox, a job's temp folder is thrown away
# when the job ends, so job 2 starts with no file and "prepared" will be
# missing from it. That is fine for a first look. To see the whole file, run
# it on your own machine against Azurite (-UseAzurite), or on a Hybrid Worker.
#
# Try it on your own machine, with Azurite running:
#   ./Hello.ps1 -RunId demo-1 -UseAzurite
#   Approve-AstroStage -RunbookId hello -RunId demo-1 -StageId apply -By alice `
#       -Context (New-AstroContext -UseDevelopmentStorage -AllowMutableAudit)
#   ./Hello.ps1 -RunId demo-1 -UseAzurite

param(
    # Names this piece of work. Pass the same value to every job of the run.
    [Parameter(Mandatory)][string]$RunId,
    # The value the "apply" stage sets.
    [string]$Value = 'on',
    # The JSON file to write. Defaults to the job's temp folder.
    [string]$Path = (Join-Path ([System.IO.Path]::GetTempPath()) 'hello-world.json'),
    # What the run is locked on. Two runs with the same resource id never
    # overlap. Any name will do here, since the file stands in for a resource.
    [string]$ResourceId = 'demo',
    # The storage account that holds Astromech's state (in Azure).
    [string]$StorageAccount,
    # Use the Azurite emulator on this machine instead of a storage account.
    [switch]$UseAzurite,
    # Who asked for the run (the pipeline passes the requester's name).
    [string]$StartedBy = 'automation',
    # For tests only: a ready-made context from New-AstroContext. Leave it out.
    [object]$Context
)

Import-Module Astromech.Automation

# Where Astromech keeps the lease, the ledger, approvals and the audit trail.
# In Azure that is a storage account reached with the managed identity. On
# your own machine it is Azurite, where the audit blob cannot be write-once,
# hence -AllowMutableAudit.
if (-not $Context) {
    $Context = if ($UseAzurite) { New-AstroContext -UseDevelopmentStorage -AllowMutableAudit }
               else { New-AstroContext -StorageAccount $StorageAccount }
    # On the emulator, make the tables and the container if they are missing.
    # In Azure a person does this once at setup, with more rights than a
    # runbook should have.
    if ($UseAzurite) { Initialize-AstroStorage -Context $Context }
}

# Read the file as a hashtable. A missing file is simply "nothing set yet".
function Read-HelloFile {
    if (-not (Test-Path -LiteralPath $Path)) { return @{} }
    return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json -AsHashtable
}

# Report one key's value as text, or "unset". Stages use this as Observe.
function Get-HelloKey([string]$Key) {
    $data = Read-HelloFile
    if ($data.ContainsKey($Key)) { return [string]$data[$Key] }
    return 'unset'
}

# Set one key and write the file back. Stages use this as Act.
function Set-HelloKey([string]$Key, [string]$To) {
    $data = Read-HelloFile
    $data[$Key] = $To
    $data | ConvertTo-Json | Set-Content -LiteralPath $Path -Encoding utf8
    "set $Key to $To in $Path"
}

$runbook = New-AstroRunbook -Name 'hello' -Version '1.0.0' -Stages @(

    # Stage 1: reversible (the default). Observe says what the key is now and
    # Desired what it should be. If they already match, Act is skipped.
    New-AstroStage -Id 'prepare' `
        -Observe { Get-HelloKey 'prepared' } `
        -Desired 'yes' `
        -Act     { Set-HelloKey 'prepared' 'yes' }

    # Stage 2: the change. -Gated: it needs an approval first, so the first
    # job stops here. -Irreversible: once started it is never started again by
    # itself. After Act, Observe runs again and must report the desired value,
    # or the stage is marked failed.
    New-AstroStage -Id 'apply' -Gated -Irreversible `
        -Observe { Get-HelloKey 'setting' } `
        -Desired { $Value } `
        -Act     { Set-HelloKey 'setting' $Value }

    # Stage 3: reversible again, the same shape as stage 1.
    New-AstroStage -Id 'verify' `
        -Observe { Get-HelloKey 'verified' } `
        -Desired 'yes' `
        -Act     { Set-HelloKey 'verified' 'yes' }
)

# Run every stage that can run. The last output line starts with
# ASTROMECH_SUMMARY and holds the outcome as JSON for the pipeline to read.
# -Parameters are saved with the run and fixed for its whole life: a second job
# with the same run id and a different value is refused.
Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Parameters @{ value = $Value; path = $Path } -StartedBy $StartedBy -Context $Context
