# Script-Stages.ps1 - a runbook whose stages are separate script files.
#
# The Automation twin of the CLI samples samples/cli/script_pwsh,
# script_python and script_csharp. It does the same job as the hello sample
# (it "deploys" a setting into a JSON file), but each stage runs a script from
# the scripts folder beside this file instead of code written inline.
#
# WHERE THIS CAN RUN
#   A cloud sandbox job gets ONE file: the runbook. The scripts folder is not
#   there. So this sample needs one of:
#     * a Hybrid Runbook Worker, with this folder copied to the worker and
#       -ScriptRoot pointing at its scripts folder; or
#     * your own machine, against Azurite (-UseAzurite).
#   To use helper code in a cloud sandbox, put it in a module in the Runtime
#   Environment instead, and call its functions from the stage blocks.
#
# OTHER LANGUAGES
#   The CLI has Python, C# and Bash versions of this sample. A cloud sandbox
#   runs PowerShell only: python, dotnet and bash are not installed, so those
#   need a Hybrid Worker that has them. On one, a stage block can run any
#   program, for example:
#       -Act { python "$ScriptRoot/set_key.py" setting $Value
#              if ($LASTEXITCODE) { throw "set_key.py exited $LASTEXITCODE" } }
#   Check $LASTEXITCODE after every native program: PowerShell does not turn a
#   non-zero exit code into an error by itself.
#
# Stages (the same three as the CLI samples):
#   prepare  runs Set-Key.ps1 to write prepared = yes.
#   apply    runs Set-Key.ps1 to write setting = -Value. Gated, irreversible.
#            Get-Key.ps1 is its check: if the value is already set, it is skipped.
#   verify   read-only: runs Get-Key.ps1 to print the setting.
#
# Try it on your own machine, with Azurite running:
#   ./Script-Stages.ps1 -RunId ps-1 -UseAzurite
#   Approve-AstroStage -RunbookId script-stages -RunId ps-1 -StageId apply -By alice `
#       -Context (New-AstroContext -UseDevelopmentStorage -AllowMutableAudit)
#   ./Script-Stages.ps1 -RunId ps-1 -UseAzurite

param(
    # Names this piece of work. Pass the same value to every job of the run.
    [Parameter(Mandatory)][string]$RunId,
    # The value the "apply" stage sets.
    [string]$Value = 'on',
    # The JSON file to write. Defaults to the job's temp folder.
    [string]$Path = (Join-Path ([System.IO.Path]::GetTempPath()) 'script-demo.json'),
    # The folder that holds Set-Key.ps1 and Get-Key.ps1. On a Hybrid Worker,
    # the folder you copied them to.
    [string]$ScriptRoot = (Join-Path $PSScriptRoot 'scripts'),
    # What the run is locked on. Any name will do for this sample.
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

# Where Astromech keeps its state: a storage account in Azure, or Azurite on
# your own machine (see the hello sample for the details).
if (-not $Context) {
    $Context = if ($UseAzurite) { New-AstroContext -UseDevelopmentStorage -AllowMutableAudit }
               else { New-AstroContext -StorageAccount $StorageAccount }
    if ($UseAzurite) { Initialize-AstroStorage -Context $Context }
}

# The two scripts every stage uses. Fail now, with a clear message, if the
# folder is not there (the usual cause: running in a cloud sandbox).
$setKey = Join-Path $ScriptRoot 'Set-Key.ps1'
$getKey = Join-Path $ScriptRoot 'Get-Key.ps1'
foreach ($script in $setKey, $getKey) {
    if (-not (Test-Path -LiteralPath $script -PathType Leaf)) {
        throw "script not found: $script. This sample needs its scripts folder: run it on a Hybrid Worker or your own machine, and set -ScriptRoot."
    }
}

# -Sources pins the scripts folder along with the runbook. A run that waits at
# the gate and comes back to an edited script is refused ("runbook-changed")
# until an approver accepts the change with Approve-AstroRepin.
$runbook = New-AstroRunbook -Name 'script-stages' -Version '1.0.0' -Sources @($ScriptRoot) -Stages @(

    # Stage 1: reversible (the default). "&" runs the script in this process,
    # and what it prints becomes the stage's output.
    New-AstroStage -Id 'prepare' `
        -Act { & $setKey -Path $Path -Key 'prepared' -Value 'yes' }

    # Stage 2: the change, gated and irreversible. Observe runs the get
    # script and Desired is the value wanted: when they already match, Act is
    # skipped, and after Act the get script must print the value or the stage
    # fails. This is the "check" and "want" pair of the CLI's ScriptStage.
    New-AstroStage -Id 'apply' -Gated -Irreversible `
        -Observe { & $getKey -Path $Path -Key 'setting' } `
        -Desired { $Value } `
        -Act     { & $setKey -Path $Path -Key 'setting' -Value $Value }

    # Stage 3: read-only. It only prints the setting, so it is always safe to
    # run again.
    New-AstroStage -Id 'verify' -ReadOnly `
        -Act { "setting is $(& $getKey -Path $Path -Key 'setting')" }
)

# Run every stage that can run. The last output line starts with
# ASTROMECH_SUMMARY and holds the outcome as JSON for the pipeline to read.
Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Parameters @{ value = $Value; path = $Path } -StartedBy $StartedBy -Context $Context
