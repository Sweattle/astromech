# ScriptStage.ps1 - a stage that runs a script in another language: Python,
# PowerShell 7, Windows PowerShell 5.1, Bash or C#.
#
# Where it runs: a Hybrid Runbook Worker (or your own machine), because the
# script file and its interpreter must be on disk. A cloud sandbox job gets
# only the runbook file, and has no python, bash or dotnet. To run Python or
# PowerShell 5.1 in the cloud, publish it as a runbook of that type and use
# New-AstroRunbookStage instead.
#
# It is the twin of the Python CLI's ScriptStage (src/astromech/scripts.py),
# with the same rules, so a script written for one runs under the other:
#
#   * Exit code 0 means the script did its work. Any other code fails the
#     stage, with the code and the end of stderr as the reason.
#   * If the interpreter cannot be started, or the script is not the file the
#     runbook was pinned with, nothing ran: the stage fails "safe to run
#     again".
#   * A script that runs past its timeout is stopped, with everything it
#     started (see Private/ProcessTree.ps1). Its outcome is unknown, so an
#     irreversible stage then waits for a person.
#   * -Check names a script whose last non-empty output line is the state of
#     the world, and -Want the state the stage should leave. -BusyCheck names
#     a script that prints "busy" or "idle".
#   * The script gets the run's parameters as ASTROMECH_PARAMETER_<NAME> environment
#     variables, plus ASTROMECH_RUNBOOK_ID, ASTROMECH_RUN_ID, ASTROMECH_STAGE,
#     ASTROMECH_RESOURCE_ID and ASTROMECH_FENCING_TOKEN. Arguments are a fixed
#     list. Nothing goes through a shell, so no parameter is read as a command.
#   * The script inherits the worker's environment, except the pipeline's
#     sign-in tokens and Astromech's storage key ($AstroWithheldVariables).
#     The names withheld (never the values) go to the log. A stage that needs
#     one names it in -Environment, which always wins. Managed identity
#     variables (IDENTITY_*) are left alone.

# The interpreters a script stage can use.
$script:AstroShells = @('python', 'pwsh', 'powershell', 'bash', 'dotnet')

# Not passed on from the worker's environment to a script: the pipeline's
# sign-in tokens and Astromech's own storage key. A script that has them can
# sign in as the runner (and write the ledger, lease or audit trail) or leak
# them. Same list as the Python CLI's WITHHELD_VARIABLES, so a script sees the
# same under both. A stage that needs one names it in -Environment.
$script:AstroWithheldVariables = @(
    'SYSTEM_ACCESSTOKEN'                                   # Azure DevOps job token
    'ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'ACTIONS_ID_TOKEN_REQUEST_URL'  # GitHub OIDC
    'ACTIONS_RUNTIME_TOKEN', 'ACTIONS_RUNTIME_URL', 'ACTIONS_RESULTS_URL', 'ACTIONS_CACHE_URL'
    'GITHUB_TOKEN', 'GH_TOKEN'
    'ASTROMECH_TABLE_CONNECTION_STRING'                    # may carry the account key
)

# Output kept for the audit record (the job log gets every line).
$script:AstroScriptStdoutKeep = 3000
$script:AstroScriptStderrKeep = 1000

# Masked in every output line before it is shown or kept: the same patterns
# as the Python CLI's nativeedge.redact_for_log.
$script:AstroSecretPatterns = @(
    '(?i)\bsig=[^&\s]+'
    '(?i)\baccountkey=[^&\s;]+'
    '(?i)\b(sas|token|password|pwd|secret)=[^&\s;]+'
)

function New-AstroScriptStage {
    <#
    .SYNOPSIS
    Declare a stage that runs a script file: Python, PowerShell 7, Windows
    PowerShell 5.1, Bash or C#.

    .DESCRIPTION
    For a Hybrid Runbook Worker (or your own machine): the script and its
    interpreter must be installed there. See ScriptStage.ps1 for the rules,
    which are the same as the Python CLI's ScriptStage.

    The script, -Check and -BusyCheck files are pinned with the runbook: an
    edit to one makes a waiting run stop as "runbook-changed". Right before
    each run the file is hashed again and refused if it changed.

    .PARAMETER Script
    The script to run. A relative path is taken from the folder of the
    runbook that declares the stage.

    .PARAMETER Shell
    python, pwsh (PowerShell 7), powershell (Windows PowerShell 5.1), bash or
    dotnet (a single-file C# program, "dotnet run --file"; needs the .NET 10
    SDK). Each is found on PATH, or set ASTROMECH_SHELL_<NAME>
    (ASTROMECH_SHELL_PYTHON) to an absolute path to pin one down.

    .PARAMETER Arguments
    Fixed arguments, passed as they are.

    .PARAMETER Check
    A script that prints the current state as its last non-empty line. Give
    it with -Want.

    .PARAMETER Want
    The state -Check should print once the stage is done: text, or a script
    block given the stage context ({ $args[0].Parameters['value'] }).

    .PARAMETER BusyCheck
    A script that prints "busy" or "idle" as its last line: whether the
    resource is in the middle of a change. It only reads.

    .PARAMETER TimeoutSeconds
    Seconds before the script is stopped. Defaults to the stage's MaxMinutes.

    .PARAMETER Environment
    Extra environment variables for the script (not secrets). A pipeline token
    that is otherwise withheld (SYSTEM_ACCESSTOKEN, ACTIONS_ID_TOKEN_*,
    GITHUB_TOKEN...) is passed on only if it is named here.

    .PARAMETER WorkingDirectory
    Where the script runs. Defaults to the current directory.

    .EXAMPLE
    New-AstroScriptStage -Id 'apply' -Gated -Irreversible -Shell python `
        -Script 'scripts/set_key.py' -Arguments 'setting' `
        -Check 'scripts/get_key.py' -Want { $args[0].Parameters['value'] }
    #>
    [CmdletBinding(DefaultParameterSetName = 'Reversible')]
    param(
        [Parameter(Mandatory)][string]$Id,
        [Parameter(Mandatory)][string]$Script,
        [Parameter(Mandatory)][ValidateSet('python', 'pwsh', 'powershell', 'bash', 'dotnet')][string]$Shell,
        [string[]]$Arguments = @(),
        [string]$Check,
        $Want,
        [string]$BusyCheck,
        [ValidateRange(1, 36000)][int]$TimeoutSeconds,
        [hashtable]$Environment = @{},
        [string]$WorkingDirectory,
        [switch]$Gated,
        [Parameter(ParameterSetName = 'ReadOnly')][switch]$ReadOnly,
        [Parameter(ParameterSetName = 'Irreversible')][switch]$Irreversible,
        [Parameter(ParameterSetName = 'Explicit')]
        [ValidateSet('reversible', 'read-only', 'soft-gate', 'irreversible', 'point-of-no-return')][string]$Reversibility,
        [ValidateRange(1, 170)][int]$MaxMinutes = 15
    )
    if ([bool]$Check -ne $PSBoundParameters.ContainsKey('Want')) { throw "stage '$Id': give both -Check and -Want, or neither" }
    if ($PSBoundParameters.ContainsKey('Want') -and $Want -isnot [string] -and $Want -isnot [scriptblock]) {
        throw "stage '$Id': -Want must be text or a script block"
    }
    # The script may never run longer than the stage says it may: the lease
    # and the time budget are worked out from MaxMinutes.
    if (-not $TimeoutSeconds) { $TimeoutSeconds = $MaxMinutes * 60 }
    if ($TimeoutSeconds -gt $MaxMinutes * 60) {
        throw "stage '$Id': -TimeoutSeconds ($TimeoutSeconds) is longer than -MaxMinutes ($MaxMinutes minutes)"
    }

    # Relative paths are taken from the folder of the runbook that calls us,
    # so the runbook works from any current directory.
    $base = if ($MyInvocation.PSScriptRoot) { $MyInvocation.PSScriptRoot } else { (Get-Location).Path }
    $files = [ordered]@{}
    foreach ($pair in @(@('script', $Script), @('check', $Check), @('busy', $BusyCheck))) {
        if (-not $pair[1]) { continue }
        $full = if ([System.IO.Path]::IsPathRooted($pair[1])) { $pair[1] } else { Join-Path $base $pair[1] }
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) {
            throw "stage '$Id': script not found: $full. A script stage needs its files on disk: run it on a Hybrid Worker or your own machine"
        }
        $full = (Resolve-Path -LiteralPath $full).Path
        # Pinned now: the hash goes into the runbook fingerprint (Spec) and
        # is checked again right before the file is run.
        $files[$pair[0]] = @{ Path = $full; Hash = Get-AstroTextHash ([System.IO.File]::ReadAllText($full)) }
    }
    foreach ($name in $Environment.Keys) {
        if ($null -eq $Environment[$name] -or $Environment[$name] -isnot [string]) { throw "stage '$Id': environment variable '$name' must be text" }
    }

    # Build an ordinary stage, then give it the script's blocks.
    $common = @{ Id = $Id; Act = $script:AstroScriptAct; Gated = $Gated; MaxMinutes = $MaxMinutes }
    if ($Check) { $common.Observe = $script:AstroScriptObserve; $common.Desired = $Want }
    if ($BusyCheck) { $common.Busy = $script:AstroScriptBusy }
    if ($ReadOnly) { $common.ReadOnly = $true }
    if ($Irreversible) { $common.Irreversible = $true }
    if ($Reversibility) { $common.Reversibility = $Reversibility }
    $stage = New-AstroStage @common

    $spec = ConvertTo-AstroJson @{
        kind        = 'script'
        shell       = $Shell
        arguments   = @($Arguments)
        timeout     = $TimeoutSeconds
        environment = $Environment
        directory   = $WorkingDirectory
        # File names and hashes, not full paths: the same runbook copied to
        # another folder (or another worker) keeps its fingerprint.
        files       = @($files.Keys | ForEach-Object { @($_, (Split-Path $files[$_].Path -Leaf), $files[$_].Hash) })
    } -Compact
    $stage | Add-Member -NotePropertyName Script -NotePropertyValue ([pscustomobject]@{
        Shell = $Shell; Files = $files; Arguments = @($Arguments); TimeoutSeconds = $TimeoutSeconds
        Environment = $Environment; WorkingDirectory = $WorkingDirectory
    })
    $stage | Add-Member -NotePropertyName Spec -NotePropertyValue $spec
    return $stage
}

# The blocks every script stage shares. They are module code, so they can
# reach the module's private helpers; the stage's own facts come from the
# stage the runner is working on ($script:AstroScriptStage, set below).
$script:AstroScriptAct = { param($StageContext) Invoke-AstroScriptAct $StageContext }
$script:AstroScriptObserve = { param($StageContext) Invoke-AstroScriptCheck $StageContext 'check' }
$script:AstroScriptBusy = { param($StageContext) Invoke-AstroScriptCheck $StageContext 'busy' }

function Get-AstroScriptSpec {
    # The script facts of the stage the runner is working on.
    param($StageContext)
    $stage = $StageContext._Stage
    if ($null -eq $stage -or $null -eq $stage.Script) { throw 'a script stage can only be run by Invoke-AstroRunbook' }
    return $stage.Script
}

function Invoke-AstroScriptAct {
    # Run the stage's script once. Exit 0 returns; anything else fails it.
    param($StageContext)
    $spec = Get-AstroScriptSpec $StageContext
    $result = Invoke-AstroScriptFile $StageContext $spec 'script' ''
    if ($result.ExitCode -ne 0) {
        # The script ran and said no: a definite failure, as in the CLI.
        Stop-AstroStage -Rejected "script $($result.Name) exited $($result.ExitCode)$(Get-AstroScriptReason $result.Stderr)"
    }
}

function Invoke-AstroScriptCheck {
    # Run the check (or busy check) script and read its last line.
    param($StageContext, [string]$Which)
    $spec = Get-AstroScriptSpec $StageContext
    $result = Invoke-AstroScriptFile $StageContext $spec $Which $Which
    $label = if ($Which -eq 'busy') { 'busy check' } else { 'check' }
    if ($result.ExitCode -ne 0) {
        throw "$label $($result.Name) exited $($result.ExitCode)$(Get-AstroScriptReason $result.Stderr)"
    }
    $last = Get-AstroLastLine $result.Stdout
    if ($Which -ne 'busy') { return $last }
    # Be strict: guessing either way would be wrong ("idle" could end a wait
    # too early, "busy" could wait for ever).
    if ($last -ieq 'busy') { return $true }
    if ($last -ieq 'idle') { return $false }
    throw "busy check $($result.Name) must print busy or idle as its last line, not '$last'"
}

function Get-AstroLastLine {
    # The last non-empty line of a script's output ('' if there is none).
    param([string]$Text)
    $lines = @($Text -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($lines.Count -eq 0) { return '' }
    return $lines[-1]
}

function Get-AstroScriptReason {
    # ": <end of stderr>" for a failure message, or ''.
    param([string]$Stderr)
    $text = $Stderr.Trim()
    if (-not $text) { return '' }
    if ($text.Length -gt 500) { $text = '...' + $text.Substring($text.Length - 500) }
    return ": $text"
}

function Protect-AstroLine {
    # Mask anything that looks like a secret before a line is shown or kept.
    param([string]$Line)
    foreach ($pattern in $script:AstroSecretPatterns) { $Line = [regex]::Replace($Line, $pattern, '***REDACTED***') }
    return $Line
}

function Find-AstroInterpreter {
    # The absolute path of the interpreter for a shell. Throws 'NotStarted'
    # (nothing ran) when it cannot be found.
    param([string]$Shell)
    $override = [Environment]::GetEnvironmentVariable("ASTROMECH_SHELL_$($Shell.ToUpperInvariant())")
    if ($override) {
        if (-not [System.IO.Path]::IsPathRooted($override) -or -not (Test-Path -LiteralPath $override -PathType Leaf)) {
            throw (New-AstroException 'NotStarted' "ASTROMECH_SHELL_$($Shell.ToUpperInvariant()) must be the absolute path of a file: '$override'")
        }
        return $override
    }
    if ($Shell -eq 'pwsh') {
        # The PowerShell 7 running this module.
        $own = Join-Path $PSHOME $(if ($IsWindows) { 'pwsh.exe' } else { 'pwsh' })
        if (Test-Path -LiteralPath $own -PathType Leaf) { return $own }
    }
    if ($Shell -eq 'bash' -and $IsWindows) {
        # Prefer Git for Windows' bash over the WSL launcher, as the CLI does.
        $git = Get-Command git -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($git) {
            $root = Split-Path (Split-Path $git.Source -Parent) -Parent
            foreach ($candidate in (Join-Path $root 'bin' 'bash.exe'), (Join-Path $root 'usr' 'bin' 'bash.exe')) {
                if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
            }
        }
    }
    $names = switch ($Shell) {
        'python' { if ($IsWindows) { @('python') } else { @('python3', 'python') } }
        'powershell' { @('powershell') }
        default { @($Shell) }
    }
    foreach ($name in $names) {
        $found = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { return $found.Source }
    }
    throw (New-AstroException 'NotStarted' "$Shell was not found on PATH (or set ASTROMECH_SHELL_$($Shell.ToUpperInvariant())); nothing was run")
}

function Get-AstroScriptArgv {
    # The interpreter's arguments for one script, the same as the CLI's _argv.
    param([string]$Shell, [string]$Path, [string[]]$Arguments)
    $rest = @($Arguments)
    switch ($Shell) {
        'python' { return @('-u', $Path) + $rest }
        'pwsh' { return @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $Path) + $rest }
        'powershell' { return @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $Path) + $rest }
        'bash' { return @($Path) + $rest }
        default { return @('run', '--file', $Path, '--') + $rest }   # dotnet
    }
}

function Invoke-AstroScriptFile {
    # Run one of the stage's files and wait for it, checking the lease every
    # second. Every output line goes to the job log as it comes (masked), and
    # the end of each stream is kept. Returns
    # @{ Name; ExitCode; Stdout; Stderr; Seconds; Interpreter }.
    param($StageContext, $Spec, [string]$Which, [string]$Label)
    $file = $Spec.Files[$Which]
    $name = Split-Path $file.Path -Leaf
    $active = $script:AstroActive
    # Before Act runs (Observe, Busy) there is no "active" stage, so reach the
    # job's log through the stage context instead.
    $say = $StageContext._Say

    # 1. Only the pinned file is ever run.
    $now = $null
    try { $now = Get-AstroTextHash ([System.IO.File]::ReadAllText($file.Path)) } catch { }
    if ($now -cne $file.Hash) {
        $why = if ($null -eq $now) { 'cannot be read' } else { "changed after the runbook was pinned (pinned $($file.Hash.Substring(0, 12)), now $($now.Substring(0, 12)))" }
        throw (New-AstroException 'NotStarted' "$name $why; nothing was run")
    }

    # 2. The process: no shell in between, the run's facts in the environment.
    $interpreter = Find-AstroInterpreter $Spec.Shell
    $info = [System.Diagnostics.ProcessStartInfo]::new($interpreter)
    foreach ($arg in (Get-AstroScriptArgv $Spec.Shell $file.Path $Spec.Arguments)) { $info.ArgumentList.Add([string]$arg) }
    $info.UseShellExecute = $false
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $info.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    if ($Spec.WorkingDirectory) { $info.WorkingDirectory = $Spec.WorkingDirectory }
    # The worker's environment, less the tokens (compared without case, as
    # Windows does). Names in -Environment are put back below, on purpose.
    $named = @($Spec.Environment.Keys | ForEach-Object { ([string]$_).ToUpperInvariant() })
    $withheld = @(@($info.Environment.Keys) | Where-Object { $script:AstroWithheldVariables -contains $_.ToUpperInvariant() } | Sort-Object)
    foreach ($key in $withheld) { [void]$info.Environment.Remove($key) }
    $withheld = @($withheld | Where-Object { $named -notcontains $_.ToUpperInvariant() })
    foreach ($key in $Spec.Environment.Keys) { $info.Environment[[string]$key] = [string]$Spec.Environment[$key] }
    $info.Environment['ASTROMECH_RUNBOOK_ID'] = $StageContext.RunbookId
    $info.Environment['ASTROMECH_RUN_ID'] = $StageContext.RunId
    $info.Environment['ASTROMECH_STAGE'] = $StageContext.StageId
    $info.Environment['ASTROMECH_RESOURCE_ID'] = $StageContext.ResourceId
    $info.Environment['ASTROMECH_FENCING_TOKEN'] = [string]$StageContext.FencingToken
    foreach ($key in $StageContext.Parameters.Keys) {
        # Same name rule as the CLI's parameter_variable.
        $info.Environment['ASTROMECH_PARAMETER_' + ([regex]::Replace([string]$key, '[^A-Za-z0-9]', '_')).ToUpperInvariant()] = [string]$StageContext.Parameters[$key]
    }
    if ($Spec.Shell -eq 'python') {
        if (-not $info.Environment.ContainsKey('PYTHONIOENCODING')) { $info.Environment['PYTHONIOENCODING'] = 'utf-8' }
        $info.Environment['PYTHONUNBUFFERED'] = '1'
    }
    if ($Spec.Shell -eq 'dotnet') {
        # No build servers left running, holding the output pipes open.
        foreach ($pair in @(@('DOTNET_NOLOGO', '1'), @('DOTNET_CLI_TELEMETRY_OPTOUT', '1'), @('MSBUILDDISABLENODEREUSE', '1'),
                @('DOTNET_CLI_USE_MSBUILD_SERVER', '0'), @('UseSharedCompilation', 'false'))) {
            if (-not $info.Environment.ContainsKey($pair[0])) { $info.Environment[$pair[0]] = $pair[1] }
        }
    }

    $prefix = "[$($StageContext.StageId)$(if ($Label) { " $Label" })] "
    if ($withheld.Count -and $say) { & $say ($prefix + 'not passed to the script: ' + ($withheld -join ', ')) }
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    $tree = New-AstroProcessTree $info
    try { $process = Start-AstroProcessTree $tree $info }
    catch {
        Close-AstroProcessTree $tree
        throw (New-AstroException 'NotStarted' "could not start $name with ${interpreter}: $($_.Exception.Message)")
    }

    $out = [System.Text.StringBuilder]::new(); $err = [System.Text.StringBuilder]::new()
    $exitedAt = $null
    $lastLease = 0
    $ended = $false
    try {
        $process.StandardInput.Close()
        $outTask = $process.StandardOutput.ReadLineAsync()
        $errTask = $process.StandardError.ReadLineAsync()
        while ($outTask -or $errTask) {
            # Take every line that has arrived, from both streams.
            $moved = $false
            foreach ($stream in 'out', 'err') {
                $task = if ($stream -eq 'out') { $outTask } else { $errTask }
                if ($null -eq $task -or -not $task.IsCompleted) { continue }
                $moved = $true
                $line = $task.GetAwaiter().GetResult()
                if ($null -eq $line) {
                    if ($stream -eq 'out') { $outTask = $null } else { $errTask = $null }
                    continue
                }
                $line = Protect-AstroLine $line
                if ($say) { & $say ($prefix + $line) }
                if ($stream -eq 'out') {
                    [void]$out.AppendLine($line)
                    if ($out.Length -gt 2 * $script:AstroScriptStdoutKeep) { [void]$out.Remove(0, $out.Length - $script:AstroScriptStdoutKeep) }
                    $outTask = $process.StandardOutput.ReadLineAsync()
                } else {
                    [void]$err.AppendLine($line)
                    if ($err.Length -gt 2 * $script:AstroScriptStderrKeep) { [void]$err.Remove(0, $err.Length - $script:AstroScriptStderrKeep) }
                    $errTask = $process.StandardError.ReadLineAsync()
                }
            }
            if (-not $moved) {
                $waiting = @(@($outTask, $errTask) | Where-Object { $null -ne $_ })
                if ($waiting.Count -gt 0) { [void][System.Threading.Tasks.Task]::WaitAny([System.Threading.Tasks.Task[]]$waiting, 250) }
            }
            # Still our lease? Checked about once a second while it runs. One
            # failed read does not kill a healthy script.
            if ($clock.Elapsed.TotalSeconds - $lastLease -ge 1) { Watch-AstroLease $StageContext._Context $StageContext._Keeper; $lastLease = $clock.Elapsed.TotalSeconds }
            if ($clock.Elapsed.TotalSeconds -gt $Spec.TimeoutSeconds) {
                throw "$name ran past its $($Spec.TimeoutSeconds)s timeout and was stopped; its outcome is unknown"
            }
            # A process the script started can hold the pipes open after the
            # script exits, so stop reading a few seconds after it has exited.
            if ($process.HasExited) {
                if ($null -eq $exitedAt) { $exitedAt = $clock.Elapsed.TotalSeconds }
                elseif ($clock.Elapsed.TotalSeconds - $exitedAt -gt 5) { break }
            }
        }
        $process.WaitForExit()
        $ended = $true
    } finally {
        # Lease lost, timed out, the job stopped from outside, or anything else:
        # never leave it running.
        if (-not $ended) { Stop-AstroProcessTree $tree $process }
        Close-AstroProcessTree $tree
    }

    $stdout = $out.ToString(); $stderr = $err.ToString()
    if ($stdout.Length -gt $script:AstroScriptStdoutKeep) { $stdout = $stdout.Substring($stdout.Length - $script:AstroScriptStdoutKeep) }
    if ($stderr.Length -gt $script:AstroScriptStderrKeep) { $stderr = $stderr.Substring($stderr.Length - $script:AstroScriptStderrKeep) }
    $result = @{
        Name = $name; ExitCode = $process.ExitCode; Stdout = $stdout; Stderr = $stderr
        Seconds = $clock.Elapsed.TotalSeconds; Interpreter = $interpreter
    }
    # For the stage's own script, keep what it did for the audit record: the
    # interpreter, exit code, the pinned hash and the end of its output.
    if ($Which -eq 'script' -and $active) {
        $text = "script $name (sha256 $($file.Hash)) ran with $interpreter, exited $($result.ExitCode) after $('{0:n1}' -f $result.Seconds)s"
        if ($stdout.Trim()) { $text += "`n--- stdout (end) ---`n" + $stdout.TrimEnd() }
        if ($stderr.Trim()) { $text += "`n--- stderr (end) ---`n" + $stderr.TrimEnd() }
        $active.S.OutputText = $(if ($text.Length -gt 6000) { $text.Substring(0, 6000) + ' ...[cut]' } else { $text })
    }
    return $result
}
