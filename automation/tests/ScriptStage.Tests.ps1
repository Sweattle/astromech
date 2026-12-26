# Pester tests for New-AstroScriptStage: a stage that runs a script in
# Python, PowerShell 7, Windows PowerShell 5.1, Bash or C#.
#
# Run them with:   Invoke-Pester -Path automation/tests/ScriptStage.Tests.ps1
#
# The scripts are real and really run, so these tests start processes. Most
# use small PowerShell 7 scripts written into the test drive, so they run
# wherever the tests run. The language cases run the CLI's own sample
# scripts (samples/cli/script_*), each skipped when its interpreter is not
# installed. The state store is in memory.

BeforeDiscovery {
    # Which interpreters this machine has, for the language cases.
    $script:Has = @{
        python     = [bool](Get-Command $(if ($IsWindows) { 'python' } else { 'python3' }) -CommandType Application -ErrorAction SilentlyContinue)
        powershell = $IsWindows -and [bool](Get-Command powershell -CommandType Application -ErrorAction SilentlyContinue)
        dotnet     = [bool](Get-Command dotnet -CommandType Application -ErrorAction SilentlyContinue)
    }
}

BeforeAll {
    Import-Module (Join-Path $PSScriptRoot '..' 'Astromech.Automation' 'Astromech.Automation.psd1') -Force
    $script:Samples = (Resolve-Path (Join-Path $PSScriptRoot '..' '..' 'samples')).Path
    # The samples say "Import-Module Astromech.Automation": let that find the
    # module in this repo. Put back in AfterAll.
    $script:OldModulePath = $env:PSModulePath
    $env:PSModulePath = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path + [System.IO.Path]::PathSeparator + $env:PSModulePath

    function New-ScriptContext {
        $ctx = New-AstroContext -InMemory -AllowMutableAudit
        Initialize-AstroStorage -Context $ctx
        return $ctx
    }

    # Write a small PowerShell 7 script into the test drive and return its path.
    function New-TestScript {
        param([string]$Name, [string]$Text)
        $path = Join-Path $TestDrive $Name
        [IO.File]::WriteAllText($path, $Text)
        return $path
    }

    function Invoke-ScriptRun {
        param($Ctx, $Runbook, [string]$RunId = 'run1', [hashtable]$Parameters = @{})
        return Invoke-AstroRunbook -Context $Ctx -Runbook $Runbook -RunId $RunId -ResourceId 'demo' `
            -Parameters $Parameters -NoHeartbeat -PassThru
    }

    function Get-Stage {
        param($Ctx, [string]$Stage, [string]$Runbook = 'scripts', [string]$RunId = 'run1')
        InModuleScope Astromech.Automation -Parameters @{ c = $Ctx; s = $Stage; b = $Runbook; r = $RunId } {
            param($c, $s, $b, $r) Get-AstroLedgerRecord $c $b $r $s 'demo'
        }
    }
}

AfterAll { $env:PSModulePath = $script:OldModulePath }

Describe 'New-AstroScriptStage: declaring it' {
    It 'needs the script on disk' {
        { New-AstroScriptStage -Id 'x' -Shell pwsh -Script (Join-Path $TestDrive 'missing.ps1') } | Should -Throw '*script not found*'
    }
    It 'needs -Check and -Want together' {
        $s = New-TestScript 'a.ps1' 'exit 0'
        { New-AstroScriptStage -Id 'x' -Shell pwsh -Script $s -Check $s } | Should -Throw '*both -Check and -Want*'
    }
    It 'keeps the script inside the stage''s time limit' {
        $s = New-TestScript 'a.ps1' 'exit 0'
        { New-AstroScriptStage -Id 'x' -Shell pwsh -Script $s -MaxMinutes 1 -TimeoutSeconds 120 } | Should -Throw '*longer than -MaxMinutes*'
    }
    It 'takes a relative path from the folder of the runbook that declares it' {
        New-Item -ItemType Directory (Join-Path $TestDrive 'rb' 'scripts') -Force | Out-Null
        [IO.File]::WriteAllText((Join-Path $TestDrive 'rb' 'scripts' 'go.ps1'), 'exit 0')
        [IO.File]::WriteAllText((Join-Path $TestDrive 'rb' 'Book.ps1'), "New-AstroScriptStage -Id 'go' -Shell pwsh -Script 'scripts/go.ps1'")
        Push-Location $TestDrive
        try { $stage = & (Join-Path $TestDrive 'rb' 'Book.ps1') } finally { Pop-Location }
        $stage.Script.Files['script'].Path | Should -BeExactly (Resolve-Path (Join-Path $TestDrive 'rb' 'scripts' 'go.ps1')).Path
    }
    It 'pins the script: editing it changes the runbook fingerprint' {
        $s = New-TestScript 'pin.ps1' 'exit 0'
        $fingerprint = {
            $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'x' -Shell pwsh -Script $s)
            InModuleScope Astromech.Automation -Parameters @{ rb = $rb } { param($rb) (Get-AstroRunbookVersion $rb).Fingerprint }
        }
        $before = & $fingerprint
        & $fingerprint | Should -BeExactly $before
        [IO.File]::WriteAllText($s, 'exit 1')
        & $fingerprint | Should -Not -Be $before
    }
}

Describe 'New-AstroScriptStage: running a script' {
    It 'runs the script with its arguments and the run''s facts, and checks the result' {
        $state = Join-Path $TestDrive 'state.txt'
        $set = New-TestScript 'set.ps1' @'
param($Value)
Set-Content -Path $env:ASTROMECH_PARAMETER_STATE_FILE -Value "$Value from $env:ASTROMECH_RUN_ID/$env:ASTROMECH_STAGE token $env:ASTROMECH_FENCING_TOKEN"
"set to $Value"
'@
        $get = New-TestScript 'get.ps1' @'
if (Test-Path $env:ASTROMECH_PARAMETER_STATE_FILE) { "noise"; (Get-Content $env:ASTROMECH_PARAMETER_STATE_FILE).Split(' ')[0] } else { 'unset' }
'@
        $ctx = New-ScriptContext
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(
            New-AstroScriptStage -Id 'apply' -Irreversible -Shell pwsh -Script $set -Arguments 'on' -Check $get -Want { $args[0].Parameters['want'] }
        )
        $result = Invoke-ScriptRun $ctx $rb -Parameters @{ 'state-file' = $state; want = 'on' }
        $result.outcome | Should -Be 'succeeded'
        Get-Content $state | Should -BeExactly 'on from run1/apply token 1'
        # The check's LAST line is the state ("noise" is ignored).
        (Get-Stage $ctx 'apply').post_condition | Should -BeExactly 'on'
        # The audit record keeps what the script did.
        $record = Get-AstroAudit -Context $ctx -RunbookId 'scripts' -RunId 'run1' | Where-Object action -eq 'stage-completed'
        ($record | ConvertTo-Json -Depth 5) | Should -BeLike '*exited 0*set to on*'
    }

    It 'does not run the script again when the check already shows the desired state' {
        $count = Join-Path $TestDrive 'count.txt'
        $set = New-TestScript 'count.ps1' "Add-Content -Path '$count' -Value x"
        $get = New-TestScript 'done.ps1' "'on'"
        $ctx = New-ScriptContext
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(
            New-AstroScriptStage -Id 'apply' -Irreversible -Shell pwsh -Script $set -Check $get -Want 'on'
        )
        (Invoke-ScriptRun $ctx $rb).outcome | Should -Be 'succeeded'
        Test-Path $count | Should -BeFalse
    }

    It 'fails the stage on a non-zero exit code, with the end of stderr' {
        $s = New-TestScript 'fail.ps1' '[Console]::Error.WriteLine("quota exceeded"); exit 7'
        $ctx = New-ScriptContext
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'apply' -Shell pwsh -Script $s)
        $result = Invoke-ScriptRun $ctx $rb
        $result.outcome | Should -Be 'failed'
        $result.message | Should -BeLike '*fail.ps1 exited 7: quota exceeded*'
    }

    It 'fails "safe to run again" when the interpreter cannot be found' {
        $s = New-TestScript 'x.sh' 'echo hi'
        $saved = $env:ASTROMECH_SHELL_BASH
        $env:ASTROMECH_SHELL_BASH = Join-Path $TestDrive 'no-such-bash'
        try {
            $ctx = New-ScriptContext
            $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'apply' -Irreversible -Shell bash -Script $s)
            $result = Invoke-ScriptRun $ctx $rb
            $result.outcome | Should -Be 'failed'
            $result.message | Should -BeLike '*safe to run again*ASTROMECH_SHELL_BASH*'
            (Get-Stage $ctx 'apply').state | Should -Be 'intended'
        } finally { $env:ASTROMECH_SHELL_BASH = $saved }
    }

    It 'refuses to run a script that changed after the runbook was pinned' {
        $s = New-TestScript 'edit.ps1' "'first'"
        $ctx = New-ScriptContext
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'apply' -Irreversible -Shell pwsh -Script $s)
        [IO.File]::WriteAllText($s, "'edited'")
        $result = Invoke-ScriptRun $ctx $rb
        $result.outcome | Should -Be 'failed'
        $result.message | Should -BeLike '*safe to run again*edit.ps1 changed after the runbook was pinned*'
    }

    It 'stops a script that runs past its timeout, and leaves an irreversible stage for a person' {
        $s = New-TestScript 'slow.ps1' 'Start-Sleep -Seconds 300'
        $ctx = New-ScriptContext
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(
            New-AstroScriptStage -Id 'apply' -Irreversible -Shell pwsh -Script $s -TimeoutSeconds 2 -MaxMinutes 1
        )
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $result = Invoke-ScriptRun $ctx $rb
        $clock.Elapsed.TotalSeconds | Should -BeLessThan 200     # it was stopped, not waited for
        $result.outcome | Should -Be 'indeterminate'
        $result.message | Should -BeLike '*timeout*outcome is unknown*'
        (Get-Stage $ctx 'apply').state | Should -Be 'in-progress'
        # Never run again by itself.
        (Invoke-ScriptRun $ctx $rb).outcome | Should -Be 'indeterminate'
    }

    It 'also stops a program whose own parent has already gone' {
        # The script starts a program that starts another and ends at once. Only
        # the last one is left, with nothing to link it to the script. It says it
        # is alive by holding a port open.
        $port = Join-Path $TestDrive 'port'
        $last = New-TestScript 'last.ps1' "`$l = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0); `$l.Start(); [IO.File]::WriteAllText('$port.new', `$l.LocalEndpoint.Port); Move-Item '$port.new' '$port'; Start-Sleep 120"
        $middle = New-TestScript 'middle.ps1' "[void][Diagnostics.Process]::Start([Diagnostics.ProcessStartInfo]@{ FileName = (Get-Process -Id `$PID).Path; Arguments = '-NoProfile -File `"$last`"'; UseShellExecute = `$false })"
        $s = New-TestScript 'first.ps1' "& (Get-Process -Id `$PID).Path -NoProfile -File '$middle'; while (-not (Test-Path '$port')) { Start-Sleep -Milliseconds 50 }; New-Item '$port.ready' | Out-Null; Start-Sleep 300"
        $book = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'go' -Shell pwsh -Script $s -Irreversible)
        # Lose the lease once the program is up: that stops the script at once.
        Mock Watch-AstroLease -ModuleName Astromech.Automation { if (Test-Path "$port.ready") { throw 'time to stop' } }
        $result = Invoke-ScriptRun (New-ScriptContext) $book
        $result.message | Should -BeLike '*time to stop*'
        $call = [Net.Sockets.TcpClient]::new()
        try { { $call.Connect('127.0.0.1', [int](Get-Content $port)) } | Should -Throw } finally { $call.Dispose() }
    }
    It 'also stops what a launcher started (a virtual environment''s python.exe)' -Skip:(-not ($IsWindows -and $script:Has.python)) {
        # That python.exe is a small launcher: it starts the real Python at once,
        # so there is hardly a moment to begin following it. The job runs in a
        # PowerShell of its own, as a real one does: in this one the code has run
        # before, which makes it quicker.
        $venv = Join-Path $TestDrive 'venv'
        & python -m venv --without-pip $venv
        $port = Join-Path $TestDrive 'venv-port'
        $child = New-TestScript 'child.py' "import os, socket, sys, time`ns = socket.create_server(('127.0.0.1', 0))`nf = open(sys.argv[1] + '.new', 'w'); f.write(str(s.getsockname()[1])); f.close()`nos.replace(sys.argv[1] + '.new', sys.argv[1])`ntime.sleep(120)`n"
        $s = New-TestScript 'parent.py' "import subprocess, sys`nsubprocess.run([sys.executable, r'$child', r'$port'])`n"
        $job = New-TestScript 'job.ps1' @"
            `$env:ASTROMECH_SHELL_PYTHON = '$(Join-Path $venv 'Scripts' 'python.exe')'
            `$module = Import-Module '$((Get-Module Astromech.Automation).Path)' -PassThru
            # Lose the lease once the program is up: that stops the script at once.
            & `$module { function script:Watch-AstroLease { if (Test-Path '$port') { throw 'time to stop' } } }
            `$ctx = New-AstroContext -InMemory -AllowMutableAudit
            Initialize-AstroStorage -Context `$ctx
            `$book = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'go' -Shell python -Script '$s' -Irreversible)
            (Invoke-AstroRunbook -Context `$ctx -Runbook `$book -RunId 'run1' -ResourceId 'demo' -NoHeartbeat -PassThru).message
"@
        & (Get-Process -Id $PID).Path -NoProfile -File $job | Out-String | Should -BeLike '*time to stop*'
        $call = [Net.Sockets.TcpClient]::new()
        try { { $call.Connect('127.0.0.1', [int](Get-Content $port)) } | Should -Throw } finally { $call.Dispose() }
    }
    It 'does not kill a running script because the lease could not be read' {
        # The script ends only once two reads in a row have failed.
        $started = Join-Path $TestDrive 'lease-started'; $seen = Join-Path $TestDrive 'lease-seen'
        $s = New-TestScript 'lease.ps1' "New-Item '$started' | Out-Null; `$end = (Get-Date).AddSeconds(50); while (-not (Test-Path '$seen')) { if ((Get-Date) -gt `$end) { exit 9 }; Start-Sleep -Milliseconds 50 }"
        $real = InModuleScope Astromech.Automation { Get-Command Test-AstroLockHeld }
        $faults = @{ count = 0 }
        Mock Test-AstroLockHeld -ModuleName Astromech.Automation {
            if ((Test-Path $started) -and -not (Test-Path $seen)) {
                $faults.count++
                if ($faults.count -eq 2) { New-Item $seen | Out-Null }
                throw 'HTTP 503 from table storage'
            }
            & $real @PesterBoundParameters
        }
        $book = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'go' -Shell pwsh -Script $s -Irreversible)
        (Invoke-ScriptRun (New-ScriptContext) $book -WarningAction SilentlyContinue).outcome | Should -Be 'succeeded'
        $faults.count | Should -Be 2     # the read really did fail while it ran
    }
    It 'masks secrets in what a script prints' {
        $s = New-TestScript 'leak.ps1' "'url https://x.blob.core.windows.net/c?sv=1&sig=abc123 password=hunter2'"
        $ctx = New-ScriptContext
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'apply' -Shell pwsh -Script $s)
        $lines = Invoke-AstroRunbook -Context $ctx -Runbook $rb -RunId 'run1' -ResourceId 'demo' -NoHeartbeat
        $text = ($lines | Out-String)
        $text | Should -Not -BeLike '*abc123*'
        $text | Should -Not -BeLike '*hunter2*'
        $text | Should -BeLike '*REDACTED*'
    }

    It 'does not pass the pipeline''s tokens to the script, and says which it held back' {
        $out = Join-Path $TestDrive 'env.txt'
        $s = New-TestScript 'dump.ps1' "Get-ChildItem env: | ForEach-Object { `$_.Name.ToUpperInvariant() + '=' + `$_.Value } | Set-Content -Path '$out'"
        $saved = @{}
        $set = @{ SYSTEM_ACCESSTOKEN = 'ado-secret'; ACTIONS_ID_TOKEN_REQUEST_TOKEN = 'gh-secret'; ASTROMECH_TABLE_CONNECTION_STRING = 'AccountKey=key-secret'; ASTROMECH_TEST_KEEP = 'kept' }
        foreach ($k in $set.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); [Environment]::SetEnvironmentVariable($k, $set[$k]) }
        try {
            $ctx = New-ScriptContext
            $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'apply' -Shell pwsh -Script $s)
            $lines = Invoke-AstroRunbook -Context $ctx -Runbook $rb -RunId 'run1' -ResourceId 'demo' -NoHeartbeat
        } finally {
            foreach ($k in $saved.Keys) { if ($null -eq $saved[$k]) { Remove-Item -Path "env:$k" -ErrorAction SilentlyContinue } else { Set-Item -Path "env:$k" -Value $saved[$k] } }
        }
        $seen = Get-Content $out
        foreach ($name in 'SYSTEM_ACCESSTOKEN', 'ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'ASTROMECH_TABLE_CONNECTION_STRING') {
            $seen | Where-Object { $_ -like "$name=*" } | Should -BeNullOrEmpty
        }
        $seen | Should -Contain 'ASTROMECH_TEST_KEEP=kept'
        $text = ($lines | Out-String)
        $text | Should -BeLike '*not passed to the script:*SYSTEM_ACCESSTOKEN*'
        $text | Should -Not -BeLike '*ado-secret*'
        $text | Should -Not -BeLike '*gh-secret*'
    }

    It 'passes a token on when the stage names it in -Environment' {
        $out = Join-Path $TestDrive 'env2.txt'
        $s = New-TestScript 'dump2.ps1' "Set-Content -Path '$out' -Value `$env:SYSTEM_ACCESSTOKEN"
        $saved = $env:SYSTEM_ACCESSTOKEN
        $env:SYSTEM_ACCESSTOKEN = 'ado-secret'
        try {
            $ctx = New-ScriptContext
            $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(
                New-AstroScriptStage -Id 'apply' -Shell pwsh -Script $s -Environment @{ SYSTEM_ACCESSTOKEN = 'on purpose' })
            $lines = Invoke-AstroRunbook -Context $ctx -Runbook $rb -RunId 'run1' -ResourceId 'demo' -NoHeartbeat
        } finally { if ($null -eq $saved) { Remove-Item env:SYSTEM_ACCESSTOKEN -ErrorAction SilentlyContinue } else { $env:SYSTEM_ACCESSTOKEN = $saved } }
        Get-Content $out | Should -BeExactly 'on purpose'
        ($lines | Out-String) | Should -Not -BeLike '*not passed to the script*'
    }

    It 'reads a busy check strictly' {
        $s = New-TestScript 'go.ps1' 'exit 0'
        $busy = New-TestScript 'busy.ps1' "'maybe'"
        $ctx = New-ScriptContext
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(New-AstroScriptStage -Id 'apply' -Shell pwsh -Script $s -BusyCheck $busy)
        $result = Invoke-ScriptRun $ctx $rb
        $result.outcome | Should -Be 'indeterminate'
        $result.message | Should -BeLike '*must print busy or idle*'
    }
}

Describe 'New-AstroScriptStage: the CLI''s sample scripts, in each language' {
    # The same scripts as samples/cli/script_<language>, so a script written
    # for the CLI runs under Automation unchanged.
    It 'runs the <Language> sample scripts with shell <Shell>' -ForEach @(
        @{ Language = 'pwsh'; Shell = 'pwsh'; Folder = 'script_pwsh'; Set = 'Set-Key.ps1'; Get = 'Get-Key.ps1'; Skip = $false }
        @{ Language = 'Windows PowerShell 5.1'; Shell = 'powershell'; Folder = 'script_pwsh'; Set = 'Set-Key.ps1'; Get = 'Get-Key.ps1'; Skip = -not $script:Has.powershell }
        @{ Language = 'Python'; Shell = 'python'; Folder = 'script_python'; Set = 'set_key.py'; Get = 'get_key.py'; Skip = -not $script:Has.python }
        @{ Language = 'C#'; Shell = 'dotnet'; Folder = 'script_csharp'; Set = 'SetKey.cs'; Get = 'GetKey.cs'; Skip = -not $script:Has.dotnet }
    ) {
        if ($Skip) { Set-ItResult -Skipped -Because "$Shell is not installed"; return }
        $root = Join-Path $script:Samples 'cli' $Folder 'scripts'
        $file = Join-Path $TestDrive "demo-$Shell.json"
        $ctx = New-ScriptContext
        $minutes = if ($Shell -eq 'dotnet') { 10 } else { 2 }
        $rb = New-AstroRunbook -Name 'scripts' -Path '' -Stages @(
            New-AstroScriptStage -Id 'apply' -Irreversible -Shell $Shell -MaxMinutes $minutes `
                -Script (Join-Path $root $Set) -Arguments 'setting' -Check (Join-Path $root $Get) -Want { $args[0].Parameters['value'] }
            New-AstroScriptStage -Id 'verify' -ReadOnly -Shell $Shell -MaxMinutes $minutes -Script (Join-Path $root $Get) -Arguments 'setting'
        )
        $result = Invoke-ScriptRun $ctx $rb -Parameters @{ path = $file; value = 'on' }
        $result.outcome | Should -Be 'succeeded'
        (Get-Content $file -Raw | ConvertFrom-Json).setting | Should -BeExactly 'on'
    }
}

Describe 'The script-languages sample' {
    It 'runs end to end with PowerShell 7 scripts, through the gate' {
        $sample = Join-Path $script:Samples 'automation' 'script-languages' 'Script-Languages.ps1'
        $file = Join-Path $TestDrive 'sample.json'
        $ctx = New-ScriptContext
        $first = & $sample -RunId 'lang-1' -Language pwsh -Path $file -Context $ctx
        ($first | Select-Object -Last 1) | Should -BeLike '*"outcome":"waiting-for-approval"*'
        Approve-AstroStage -Context $ctx -RunbookId 'script-languages' -RunId 'lang-1' -StageId 'apply' -By 'alice'
        $second = & $sample -RunId 'lang-1' -Language pwsh -Path $file -Context $ctx
        ($second | Select-Object -Last 1) | Should -BeLike '*"outcome":"succeeded"*'
        (Get-Content $file -Raw | ConvertFrom-Json).setting | Should -BeExactly 'on'
    }
}
