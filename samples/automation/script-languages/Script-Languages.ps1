# Script-Languages.ps1 - a runbook whose stages are scripts in another
# language: Python, PowerShell 7, Windows PowerShell 5.1 or C#.
#
# The Automation twin of the CLI samples samples/cli/script_python,
# script_pwsh and script_csharp. It runs THE SAME script files as those
# samples, through New-AstroScriptStage, so a script written for the CLI runs
# here unchanged. It does the same job as the hello sample: it "deploys" a
# setting into a JSON file.
#
# WHERE THIS CAN RUN
#   A Hybrid Runbook Worker that has the interpreter installed (python, pwsh,
#   powershell or the .NET 10 SDK), with the scripts copied to it and
#   -ScriptRoot pointing at them; or your own machine, against Azurite. A
#   cloud sandbox job cannot run it: it gets only this file, and has no
#   python or dotnet. To run Python or PowerShell 5.1 in the cloud, publish
#   the code as a runbook of that type and start it with
#   New-AstroRunbookStage (see the child-runbook sample).
#
# Stages (the same three as the CLI samples):
#   prepare  runs the set script to write prepared = yes.
#   apply    runs the set script to write setting = -Value. Gated,
#            irreversible. The get script is its check: if the value is
#            already set, the stage is skipped.
#   verify   read-only: runs the get script to print the setting.
#
# Try it on your own machine, with Azurite running:
#   ./Script-Languages.ps1 -RunId py-1 -Language python -UseAzurite
#   Approve-AstroStage -RunbookId script-languages -RunId py-1 -StageId apply -By alice `
#       -Context (New-AstroContext -UseDevelopmentStorage -AllowMutableAudit)
#   ./Script-Languages.ps1 -RunId py-1 -Language python -UseAzurite

param(
    # Names this piece of work. Pass the same value to every job of the run.
    [Parameter(Mandatory)][string]$RunId,
    # Which scripts to run. 'powershell' runs the PowerShell scripts with
    # Windows PowerShell 5.1 instead of PowerShell 7.
    [ValidateSet('python', 'pwsh', 'powershell', 'csharp')][string]$Language = 'python',
    # The value the "apply" stage sets.
    [string]$Value = 'on',
    # The JSON file to write. Defaults to the job's temp folder.
    [string]$Path = (Join-Path ([System.IO.Path]::GetTempPath()) 'script-languages-demo.json'),
    # The folder that holds the scripts. Defaults to the CLI sample's own
    # scripts folder in this repo; on a Hybrid Worker, the folder you copied
    # them to.
    [string]$ScriptRoot,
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

# Each language: the interpreter, the CLI sample folder, and the two scripts.
$languages = @{
    python     = @{ Shell = 'python'; Folder = 'script_python'; Set = 'set_key.py'; Get = 'get_key.py'; Minutes = 5 }
    pwsh       = @{ Shell = 'pwsh'; Folder = 'script_pwsh'; Set = 'Set-Key.ps1'; Get = 'Get-Key.ps1'; Minutes = 5 }
    powershell = @{ Shell = 'powershell'; Folder = 'script_pwsh'; Set = 'Set-Key.ps1'; Get = 'Get-Key.ps1'; Minutes = 5 }
    # The first "dotnet run --file" of a C# file builds it, which takes a while.
    csharp     = @{ Shell = 'dotnet'; Folder = 'script_csharp'; Set = 'SetKey.cs'; Get = 'GetKey.cs'; Minutes = 10 }
}
$pick = $languages[$Language]
if (-not $ScriptRoot) { $ScriptRoot = Join-Path $PSScriptRoot '..' '..' 'cli' $pick.Folder 'scripts' }
$set = Join-Path $ScriptRoot $pick.Set
$get = Join-Path $ScriptRoot $pick.Get

# The scripts read the JSON file's path and the value from the run's parameters
# (ASTROMECH_PARAMETER_PATH and ASTROMECH_PARAMETER_VALUE), as they do under the CLI.
# Each file is pinned with the runbook: a run that waits at the gate and
# comes back to an edited script is refused ("runbook-changed") until an
# approver accepts the change with Approve-AstroRepin.
$runbook = New-AstroRunbook -Name 'script-languages' -Version '1.0.0' -Stages @(

    # Stage 1: reversible (the default). What the script prints goes to the
    # job log as it runs.
    New-AstroScriptStage -Id 'prepare' -Shell $pick.Shell -Script $set -Arguments 'prepared', 'yes' -MaxMinutes $pick.Minutes

    # Stage 2: the change, gated and irreversible. The get script is the
    # check, and -Want is the value it should print: when they already match,
    # the script is not run, and after it runs the check must print the value
    # or the stage fails.
    New-AstroScriptStage -Id 'apply' -Gated -Irreversible -Shell $pick.Shell -MaxMinutes $pick.Minutes `
        -Script $set -Arguments 'setting' -Check $get -Want $Value

    # Stage 3: read-only. It only prints the setting, so it is always safe to
    # run again.
    New-AstroScriptStage -Id 'verify' -ReadOnly -Shell $pick.Shell -Script $get -Arguments 'setting' -MaxMinutes $pick.Minutes
)

# Run every stage that can run. The last output line starts with
# ASTROMECH_SUMMARY and holds the outcome as JSON for the pipeline to read.
Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Parameters @{ value = $Value; path = $Path; language = $Language } -StartedBy $StartedBy -Context $Context
