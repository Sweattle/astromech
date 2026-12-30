# Pester tests for Astromech.Automation, run entirely in memory.
#
# Run them with:   Invoke-Pester -Path automation/tests
#
# Nothing here touches Azure or even an emulator: New-AstroContext -InMemory
# keeps tables and blobs in hashtables and uses a fake clock, so lease expiry
# can be tested in an instant. The Azurite tests are in a separate file.
#
# Each Describe block is one safety piece. The cases mirror the edge cases
# the Python CLI's tests cover.

BeforeAll {
    Import-Module (Join-Path $PSScriptRoot '..' 'Astromech.Automation' 'Astromech.Automation.psd1') -Force

    # A fresh in-memory store with its tables and container made.
    function New-TestContext {
        param([string]$AuditStore = 'Blob')
        $ctx = New-AstroContext -InMemory -AuditStore $AuditStore -AllowMutableAudit
        Initialize-AstroStorage -Context $ctx
        return $ctx
    }

    # A pretend resource: "world" holds its state, "acts" counts how many
    # times each stage really acted. Stage blocks change these.
    function New-World { return @{ tag = 'old'; acts = @{}; throwIn = $null } }

    # The sample runbook: a read-only look, then a gated irreversible change,
    # then a reversible tidy-up.
    function New-TestRunbook {
        param($World, [string]$Value = 'new', [string]$Version, [string]$TagPolicy = 'irreversible')
        $w = $World
        $stages = @(
            New-AstroStage -Id 'show' -ReadOnly -Act { $w.acts.show = 1 + [int]$w.acts.show; "tag is $($w.tag)" }.GetNewClosure()
            New-AstroStage -Id 'tag' -Gated -Reversibility $TagPolicy `
                -Observe { $w.tag }.GetNewClosure() `
                -Desired $Value `
                -Act {
                    $w.acts.tag = 1 + [int]$w.acts.tag
                    if ($w.throwIn -eq 'before') { throw 'network error before the change' }
                    if ($w.throwIn -eq 'notstarted') { Stop-AstroStage -NotStarted 'throttled' }
                    if ($w.throwIn -eq 'rejected') { Stop-AstroStage -Rejected 'name taken' }
                    $w.tag = $w.value
                    if ($w.throwIn -eq 'after') { throw 'network error after the change' }
                }.GetNewClosure()
            New-AstroStage -Id 'tidy' -Act { $w.acts.tidy = 1 + [int]$w.acts.tidy }.GetNewClosure()
        )
        $World.value = $Value
        $extra = @{}
        if ($Version) { $extra.Version = $Version }
        return New-AstroRunbook -Name 'tag-group' -Stages $stages -Path '' @extra
    }

    function Invoke-TestRun {
        param($Ctx, $Runbook, [string]$RunId = 'run1', [hashtable]$Parameters = @{ value = 'new' }, [int]$Budget = 165)
        return Invoke-AstroRunbook -Context $Ctx -Runbook $Runbook -RunId $RunId -ResourceId '/subs/1/rg/demo' `
            -Parameters $Parameters -StartedBy 'pipeline 42' -TimeBudgetMinutes $Budget -NoHeartbeat -PassThru
    }
}

Describe 'Keys and JSON (must match the Python CLI byte for byte)' {
    It 'encodes a resource id into a table-safe key and nothing else' {
        InModuleScope Astromech.Automation {
            ConvertTo-AstroKeySegment 'deploy|run/7?x#y' | Should -BeExactly 'deploy|run%2F7%3Fx%23y'
            ConvertTo-AstroKeySegment '100%' | Should -BeExactly '100%25'
            ConvertTo-AstroKeySegment 'plain-key_1' | Should -BeExactly 'plain-key_1'
        }
    }
    It 'refuses a key longer than 1 KiB' {
        InModuleScope Astromech.Automation { { ConvertTo-AstroKeySegment ('/' * 400) } | Should -Throw '*max 1024*' }
    }
    It 'names the audit blob like the Python CLI' {
        InModuleScope Astromech.Automation { Get-AstroAuditBlobName 'deploy' 'run/7' | Should -BeExactly 'deploy/run%2F7.jsonl' }
    }
    It 'writes compact JSON with sorted keys, like json.dumps(sort_keys=True, separators=(",", ":"))' {
        InModuleScope Astromech.Automation {
            $value = @{ b = 1; a = 'x"y'; c = $null; d = @(); e = $true; f = @(1, 'two') }
            ConvertTo-AstroJson $value -Compact -Unicode | Should -BeExactly '{"a":"x\"y","b":1,"c":null,"d":[],"e":true,"f":[1,"two"]}'
        }
    }
    It 'writes spaced, ASCII-only JSON, like plain json.dumps(sort_keys=True)' {
        InModuleScope Astromech.Automation {
            ConvertTo-AstroJson @{ name = "caf$([char]0xE9)"; n = 2 } | Should -BeExactly ('{"n": 2, "name": "caf' + [char]92 + 'u00e9"}')
            ConvertTo-AstroJson @{ name = "caf$([char]0xE9)" } -Unicode | Should -BeExactly "{`"name`": `"caf$([char]0xE9)`"}"
        }
    }
    It 'reads JSON back without turning date-like strings into dates' {
        InModuleScope Astromech.Automation {
            $back = ConvertFrom-AstroJson '{"t":"2026-11-13T18:46:23.000000+00:00","n":3,"list":[],"none":null}'
            $back['t'] | Should -BeOfType [string]
            $back['n'] | Should -Be 3
            $back['list'].Count | Should -Be 0
            $back.ContainsKey('none') | Should -BeTrue
        }
    }
}

Describe 'Lease (one job at a time on a resource)' {
    BeforeEach { $ctx = New-TestContext }

    It 'gives the first job token 1 and refuses a second job' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $lease = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $lease.Token | Should -Be 1
            { Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5)) } | Should -Throw '*another job holds the lease*'
        }
    }
    It 'lets a new job take over an expired lease with a higher token' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $first = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $ctx.FakeClock.Utc = $ctx.FakeClock.Utc.AddMinutes(6)
            $second = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $second.Token | Should -Be 2
            # The first holder is now fenced out: its renewal is refused.
            $keeper = New-AstroKeeper $first ([timespan]::FromMinutes(5))
            Invoke-AstroBeat $ctx $keeper -MinimumTtl ([timespan]::FromMinutes(30)) | Should -BeFalse
            { Assert-AstroLease $ctx $keeper } | Should -Throw '*lease*'
        }
    }
    It 'makes release final: a released lease cannot be renewed' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $lease = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $keeper = New-AstroKeeper $lease ([timespan]::FromMinutes(5))
            Stop-AstroKeeper $ctx $keeper
            { Assert-AstroLease $ctx $keeper } | Should -Throw '*released*'
            # Free straight away for the next job, which gets a higher token.
            (Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))).Token | Should -Be 2
        }
    }
    It 'stretches the lease for a long stage and never shortens it' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $lease = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $keeper = New-AstroKeeper $lease ([timespan]::FromMinutes(5))
            Invoke-AstroBeat $ctx $keeper -MinimumTtl ([timespan]::FromMinutes(60)) | Should -BeTrue
            $long = $keeper.Lease.ExpiresAt
            Invoke-AstroBeat $ctx $keeper | Should -BeTrue          # an ordinary beat
            $keeper.Lease.ExpiresAt | Should -Be $long               # did not pull the expiry in
            $ctx.FakeClock.Utc = $ctx.FakeClock.Utc.AddMinutes(30)
            { Assert-AstroLease $ctx $keeper } | Should -Not -Throw   # still held half an hour in
        }
    }
    It 'notices an expired lease before acting' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $keeper = New-AstroKeeper (Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))) ([timespan]::FromMinutes(5))
            $ctx.FakeClock.Utc = $ctx.FakeClock.Utc.AddMinutes(6)
            { Assert-AstroLease $ctx $keeper } | Should -Throw '*expired*'
        }
    }
}

Describe 'Watching the lease while a script runs' {
    BeforeEach {
        $ctx = New-TestContext
        $keeper = InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            New-AstroKeeper (Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))) ([timespan]::FromMinutes(5))
        }
    }
    It 'calls a lease that runs out during a failing read lost, not unchecked' {
        Mock Test-AstroLockHeld -ModuleName Astromech.Automation { $ctx.FakeClock.Utc = $ctx.FakeClock.Utc.AddMinutes(6); throw 'HTTP 503' }
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; keeper = $keeper } {
            { Assert-AstroLeaseNotLost $ctx $keeper } | Should -Throw '*expired*'
        }
    }
    It 'asks for a quick answer, and leaves the context as it was' {
        $asked = @{}
        Mock Test-AstroLockHeld -ModuleName Astromech.Automation { $asked.seconds = ($Context.RequestDeadline - [datetime]::UtcNow).TotalSeconds; $true }
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; keeper = $keeper } { Watch-AstroLease $ctx $keeper }
        $asked.seconds | Should -BeGreaterThan 0
        $asked.seconds | Should -BeLessOrEqual 5
        $ctx.ContainsKey('RequestDeadline') | Should -BeFalse
    }
    It 'gives up on a request that takes longer than the context allows' {
        # A server that takes the call and never answers.
        $server = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
        $server.Start()
        try {
            $slow = New-AstroContext -UseDevelopmentStorage
            $slow.TableEndpoint = "http://127.0.0.1:$($server.LocalEndpoint.Port)/devstoreaccount1"
            $slow.RequestDeadline = [datetime]::UtcNow.AddSeconds(1)
            $clock = [Diagnostics.Stopwatch]::StartNew()
            InModuleScope Astromech.Automation -Parameters @{ slow = $slow } { { Read-AstroLock $slow '/res' } | Should -Throw }
            $clock.Elapsed.TotalSeconds | Should -BeLessThan 60      # the client's own limit is 100
        } finally { $server.Stop() }
    }
    It 'looks only at the clock while the heartbeat is renewing the lease' {
        $gate = [hashtable]::Synchronized(@{ Held = $false; LetGo = $false })
        $other = [powershell]::Create()
        [void]$other.AddScript({
            param($keeper, $gate)
            [System.Threading.Monitor]::Enter($keeper.SyncRoot)
            try { $gate.Held = $true; while (-not $gate.LetGo) { Start-Sleep -Milliseconds 20 } }
            finally { [System.Threading.Monitor]::Exit($keeper.SyncRoot) }
        }).AddArgument($keeper).AddArgument($gate)
        $running = $other.BeginInvoke()
        try {
            while (-not $gate.Held) { Start-Sleep -Milliseconds 20 }
            Mock Test-AstroLockHeld -ModuleName Astromech.Automation { throw 'it was asked' }
            InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; keeper = $keeper } {
                { Watch-AstroLease $ctx $keeper } | Should -Not -Throw
                $ctx.FakeClock.Utc = $ctx.FakeClock.Utc.AddMinutes(6)
                { Watch-AstroLease $ctx $keeper } | Should -Throw '*expired*'
            }
            Should -Invoke Test-AstroLockHeld -ModuleName Astromech.Automation -Times 0
        } finally { $gate.LetGo = $true; [void]$other.EndInvoke($running); $other.Dispose() }
    }
}

Describe 'Ledger (resume without repeating)' {
    BeforeEach {
        $ctx = New-TestContext
        $run = @{ runbook_id = 'deploy'; run_id = 'r1'; resource_id = '/res' }
        $stage = New-AstroStage -Id 'apply' -Irreversible -Act { }
    }

    It 'walks intended -> in-progress -> completed and bumps the version each time' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; run = $run; stage = $stage } {
            $rec = Add-AstroLedgerIntent $ctx $run $stage 3 'secondary' 'primary'
            $rec.state | Should -Be 'intended'
            $rec = Update-AstroLedger $ctx $rec begin 3
            $rec = Update-AstroLedger $ctx $rec complete 3 'primary'
            $rec.state | Should -Be 'completed'
            $rec.version | Should -Be 2
            (Get-AstroLedgerRecord $ctx 'deploy' 'r1' 'apply' '/res').post_condition | Should -Be 'primary'
        }
    }
    It 'refuses to record the same stage twice' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; run = $run; stage = $stage } {
            [void](Add-AstroLedgerIntent $ctx $run $stage 1 'a' 'b')
            { Add-AstroLedgerIntent $ctx $run $stage 1 'a' 'b' } | Should -Throw '*already recorded*'
        }
    }
    It 'refuses a job with a stale fencing token' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; run = $run; stage = $stage } {
            $rec = Add-AstroLedgerIntent $ctx $run $stage 5 'a' 'b'
            { Update-AstroLedger $ctx $rec begin 4 } | Should -Throw '*stale fencing token*'
        }
    }
    It 'refuses to complete when the result is not what was promised' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; run = $run; stage = $stage } {
            $rec = Update-AstroLedger $ctx (Add-AstroLedgerIntent $ctx $run $stage 1 'a' 'b') begin 1
            { Update-AstroLedger $ctx $rec complete 1 'something else' } | Should -Throw "*observed 'something else'*"
        }
    }
    It 'never reopens a completed stage' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; run = $run; stage = $stage } {
            $rec = Update-AstroLedger $ctx (Add-AstroLedgerIntent $ctx $run $stage 1 'a' 'b') begin 1
            $rec = Update-AstroLedger $ctx $rec complete 1 'b'
            { Update-AstroLedger $ctx $rec reopen 2 'why' } | Should -Throw '*state is completed*'
        }
    }
    It 'lets a newer lease adopt an in-progress record, and fences the old one' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; run = $run; stage = $stage } {
            $rec = Update-AstroLedger $ctx (Add-AstroLedgerIntent $ctx $run $stage 1 'a' 'b') begin 1
            $adopted = Update-AstroLedger $ctx $rec resume 2
            $adopted.fencing_token | Should -Be 2
            { Update-AstroLedger $ctx $rec complete 1 'b' } | Should -Throw '*stale fencing token*'
        }
    }
}

Describe 'A gated run across several jobs' {
    BeforeEach {
        $ctx = New-TestContext
        $world = New-World
        $book = New-TestRunbook $world
    }

    It 'stops at the gate, resumes after approval, and does each step once' {
        # Job 1: runs "show", then stops at the gated "tag".
        $first = Invoke-TestRun $ctx $book
        $first.outcome | Should -Be 'waiting-for-approval'
        $first.stage | Should -Be 'tag'
        $first.exit_code | Should -Be 2
        $world.acts.show | Should -Be 1
        $world.acts.tag | Should -BeNullOrEmpty

        # Job 2 without an approval: still waiting, and "show" is not repeated.
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'waiting-for-approval'
        $world.acts.show | Should -Be 1

        # The approver (a different identity in real life) approves.
        $approval = Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'alice' -Evidence 'https://dev.azure.com/x/approvals/9'
        $approval.Created | Should -BeTrue

        # Job 3: finishes.
        $last = Invoke-TestRun $ctx $book
        $last.outcome | Should -Be 'succeeded'
        $world.tag | Should -Be 'new'
        $world.acts.tag | Should -Be 1
        $world.acts.tidy | Should -Be 1
        ($last.stages | ForEach-Object { $_.state }) | Should -Be @('completed', 'completed', 'completed')

        # Job 4: the run is finished; nothing happens at all.
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $world.acts.tag | Should -Be 1

        # The audit trail is intact and names the approver.
        $report = Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run1'
        $report.Ok | Should -BeTrue
        $report.HeadHash | Should -Be $last.audit_head
        $trail = @(Get-AstroAudit -Context $ctx -Runbook $book -RunId 'run1')
        ($trail | Where-Object Action -eq 'approval-recorded').By | Should -Be 'alice'
        ($trail | Where-Object { $_.Action -eq 'stage-completed' -and $_.Stage -eq 'tag' }).By | Should -Be 'alice'
        ($trail | Where-Object { $_.Action -eq 'stage-completed' -and $_.Stage -eq 'tag' }).Evidence | Should -Be 'https://dev.azure.com/x/approvals/9'
    }

    It 'prints progress lines and a JSON summary, and ends the job in error on failure' {
        $lines = @(Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run1' -ResourceId '/subs/1/rg/demo' -NoHeartbeat)
        $lines | Should -Contain '[1/3] show started'
        $lines | Should -Contain 'tag is old'
        $lines[-1] | Should -BeLike 'ASTROMECH_SUMMARY {*"outcome":"waiting-for-approval"*'

        [void](Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'alice')
        $world.throwIn = 'rejected'
        { Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run1' -ResourceId '/subs/1/rg/demo' -NoHeartbeat } |
            Should -Throw '*ended failed at stage tag*'
    }

    It 'keeps the first approval and ignores a second one' {
        [void](Invoke-TestRun $ctx $book)
        [void](Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'alice')
        $again = Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'mallory'
        $again.Created | Should -BeFalse
        $again.ApprovedBy | Should -Be 'alice'
    }

    It 'refuses to approve a stage that is not gated, or does not exist' {
        { Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'show' -By 'alice' } | Should -Throw '*not gated*'
        { Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'nope' -By 'alice' } | Should -Throw '*no stage*'
    }

    It 'accepts an approval made before the run reaches the gate, and audits it late' {
        # The approver has only the runbook id (no runbook object, no run yet).
        [void](Approve-AstroStage -Context $ctx -RunbookId 'tag-group' -RunId 'run1' -StageId 'tag' -By 'alice')
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $record = Get-AstroAudit -Context $ctx -Runbook $book -RunId 'run1' | Where-Object Action -eq 'approval-recorded'
        $record.After | Should -BeLike '*recorded late*'
        (Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run1').Ok | Should -BeTrue
    }

    It 'completes a stage that is already as desired without acting' {
        $world.tag = 'new'    # someone already made the change
        [void](Approve-AstroStage -Context $ctx -RunbookId 'tag-group' -RunId 'run1' -StageId 'tag' -By 'alice')
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $world.acts.tag | Should -BeNullOrEmpty
    }

    It 'still reads a run saved before inputs became parameters' {
        InModuleScope Astromech.Automation {
            $row = ConvertTo-AstroRunEntity @{
                runbook_id = 'book'; run_id = 'run1'; parameters = @{ value = 'on' }
            }
            $row.inputs = $row.parameters
            $row.Remove('parameters')
            (ConvertFrom-AstroRunEntity $row).parameters['value'] | Should -Be 'on'
        }
    }

    It 'refuses a run id reused for other parameters' {
        [void](Invoke-TestRun $ctx $book)
        { Invoke-TestRun $ctx $book -Parameters @{ value = 'different' } } | Should -Throw '*different parameters*'
    }

    It 'reports busy and does nothing while another job holds the lease' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            [void](Lock-AstroResource $ctx '/subs/1/rg/demo' ([timespan]::FromMinutes(5)))
        }
        $result = Invoke-TestRun $ctx $book
        $result.outcome | Should -Be 'busy'
        $result.exit_code | Should -Be 4
        $world.acts.Count | Should -Be 0
    }

    It 'shows run status across jobs' {
        [void](Invoke-TestRun $ctx $book)
        $status = Get-AstroRunStatus -Context $ctx -Runbook $book -RunId 'run1'
        $status.State | Should -Be 'waiting-for-approval'
        $status.CurrentStage | Should -Be 'tag'
        $status.Busy | Should -BeFalse
        ($status.Stages | ForEach-Object { $_.State }) | Should -Be @('completed', 'not-started', 'not-started')
        (Get-AstroRunStatus -Context $ctx -Runbook $book -RunId 'never').Count | Should -Be 0
    }
}

Describe 'A rerun goes back to waiting for Azure (the restart gap)' {
    BeforeAll {
        # A pretend Cosmos DB failover with a pretend Azure behind it.
        #   die       'before-save': the job dies after sending, before the URL
        #             is saved. 'after-save': it dies during the wait.
        #             $null: Act returns straight after saving and leaves the
        #             waiting to Astromech.
        #   answers   what Azure says each time the saved URL is asked
        #             ('InProgress' once they run out). On 'Succeeded' the
        #             pretend account moves to westus, as the real one would.
        #   busyFor   how many looks the account stays "Updating" for the Busy
        #             block ($null: the stage has no Busy block).
        #   lands     does the change arrive once the account settles?
        function New-Failover {
            param([string]$Die = 'after-save', [string[]]$Answers = @(), $BusyFor = $null, [bool]$Lands = $true, [string]$Policy = 'irreversible')
            $w = @{ region = 'eastus'; acts = 0; polls = 0; die = $Die; busyFor = $BusyFor; lands = $Lands
                answers = [System.Collections.Generic.List[string]]::new([string[]]$Answers)
                url = 'https://management.azure.com/subscriptions/0/operations/abc?api-version=2024-11-15' }
            $extra = @{}
            if ($null -ne $BusyFor) {
                $extra.Busy = {
                    if ($w.busyFor -gt 0) { $w.busyFor--; return $true }
                    if ($w.lands) { $w.region = 'westus' }
                    return $false
                }.GetNewClosure()
            }
            $stage = New-AstroStage -Id 'failover' -Reversibility $Policy -Observe { $w.region }.GetNewClosure() -Desired 'westus' @extra -Act {
                $w.acts++
                $die = $w.die; $w.die = $null      # only the first job dies
                if ($die -eq 'before-save') { throw 'the job was stopped after sending the request' }
                # Azure said "202 Accepted": save where to ask, before waiting.
                Save-AstroOperation -Url $w.url
                if ($die -eq 'after-save') { throw 'the job was stopped during the wait' }
            }.GetNewClosure()
            $w.book = New-AstroRunbook -Name 'failover' -Path '' -Stages @($stage)
            return $w
        }

        # A context whose "Azure" answers a GET of the saved URL from the
        # world's list of answers.
        function New-FailoverContext {
            param($World)
            $w = $World
            $ctx = New-AstroContext -InMemory -AllowMutableAudit -OperationReader {
                param($url)
                $w.polls++
                $status = 'InProgress'
                if ($w.answers.Count -gt 0) { $status = $w.answers[0]; $w.answers.RemoveAt(0) }
                if ($status -in '404', '503') { return @{ StatusCode = [int]$status; Content = '' } }
                if ($status -eq 'reset') { throw 'socket reset' }
                if ($status -eq 'Succeeded') { $w.region = 'westus' }
                $body = @{ status = $status }
                if ($status -eq 'Failed') { $body.error = @{ code = 'Conflict'; message = 'region offline' } }
                return @{ StatusCode = 200; Content = ($body | ConvertTo-Json -Compress) }
            }.GetNewClosure()
            Initialize-AstroStorage -Context $ctx
            return $ctx
        }
    }

    It 'polls the saved URL and finishes when Azure does' {
        $w = New-Failover -Answers 'InProgress', 'InProgress', 'Succeeded'
        $ctx = New-FailoverContext $w
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'indeterminate'    # the first job dies mid-wait

        $second = Invoke-TestRun $ctx $w.book
        $second.outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1        # the failover was never sent twice
        $w.polls | Should -Be 3       # asked, waited, asked, waited, asked
    }

    It 'ends paused, not indeterminate, when Azure is still working at the stage''s time limit' {
        $w = New-Failover            # Azure keeps saying "InProgress"
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)

        $second = Invoke-TestRun $ctx $w.book
        $second.outcome | Should -Be 'paused'
        $second.exit_code | Should -Be 6
        $second.message | Should -BeLike '*still working*same run id*'
        $w.acts | Should -Be 1
        # Nothing is marked as needing a person: the run is still running and
        # the stage still holds its URL.
        (Get-AstroRunStatus -Context $ctx -Runbook $w.book -RunId 'run1').State | Should -Be 'running'
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $rec = Get-AstroLedgerRecord $ctx 'failover' 'run1' 'failover' '/subs/1/rg/demo'
            $rec.state | Should -Be 'in-progress'
            Get-AstroSavedOperation $rec.lro_token | Should -BeLike 'https://management.azure.com/*'
        }
        (Get-AstroAudit -Context $ctx -Runbook $w.book -RunId 'run1').Action | Should -Contain 'stage-still-running'

        # The next job carries on waiting, and Azure finishes this time.
        $w.answers.Add('InProgress'); $w.answers.Add('Succeeded')
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
        (Test-AstroAudit -Context $ctx -Runbook $w.book -RunId 'run1').Ok | Should -BeTrue
    }

    It 'fails the stage when Azure says the operation failed' {
        $w = New-Failover -Answers 'InProgress', 'Failed'
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)
        $second = Invoke-TestRun $ctx $w.book
        $second.outcome | Should -Be 'failed'
        $second.message | Should -BeLike '*operation-failed*Conflict*region offline*'
        $w.acts | Should -Be 1
    }

    It 'with no URL saved, waits while the Busy block says the account is mid-change' {
        # The job died between sending the request and saving the URL.
        $w = New-Failover -Die 'before-save' -BusyFor 2
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)
        $second = Invoke-TestRun $ctx $w.book
        $second.outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
        $w.polls | Should -Be 0       # there was no URL to ask
    }

    It 'with no URL and an idle account, still leaves the decision to a person' {
        # The one case left: nothing saved, Azure is not working on anything,
        # and the change is not there. "Never arrived" cannot be told from
        # "arrived and was refused", so it is not sent again.
        $w = New-Failover -Die 'before-save' -BusyFor 0 -Lands $false
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)
        $second = Invoke-TestRun $ctx $w.book
        $second.outcome | Should -Be 'indeterminate'
        $second.message | Should -BeLike '*Azure is not working on it now*'
        $w.acts | Should -Be 1
    }

    It 'falls back to the Busy block when <why>' -ForEach @(
        @{ why = 'Azure no longer has the operation'; answers = @('404') * 3 }
        @{ why = 'the URL can never be read'; answers = @('503') * 9 }
    ) {
        $w = New-Failover -Answers $answers -BusyFor 1
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'does not end a wait on an unreadable look: <answers>' -ForEach @(
        @{ answers = @('InProgress', 'reset', 'InProgress', 'Succeeded') }
        @{ answers = @('InProgress', '503', '503', '503', '503', 'Succeeded') }   # a longer outage
        @{ answers = @('503', 'InProgress', 'Succeeded') }                        # the very first look
    ) {
        $w = New-Failover -Die $null -Answers $answers
        $ctx = New-FailoverContext $w
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
        $w.polls | Should -Be $answers.Count
    }

    It 'does not send a reversible step twice on an unreadable look: <answers>' -ForEach @(
        @{ answers = @('InProgress', 'reset', 'Succeeded') }
        @{ answers = @('reset', 'Succeeded') }
    ) {
        $w = New-Failover -Policy 'reversible' -Answers $answers
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'does not let an idle resource outweigh a URL that could not be asked: <answers>' -ForEach @(
        @{ answers = @('InProgress', '503', 'reset', '503', 'InProgress', 'Succeeded') }
        @{ answers = @('503', 'InProgress', 'Succeeded') }
    ) {
        # Busy says "idle" although Azure is at work, as it may just after the
        # request was accepted.
        $w = New-Failover -Die $null -Answers $answers -BusyFor 0 -Lands $false
        $ctx = New-FailoverContext $w
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.polls | Should -Be $answers.Count
    }

    It 'does not send a reversible step again because the resource looks idle' {
        $w = New-Failover -Policy 'reversible' -Answers 'InProgress', '503', 'Succeeded' -BusyFor 0 -Lands $false
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'does not send a reversible step again in the next job when Azure cannot be asked' {
        $w = New-Failover -Policy 'reversible' -Die $null      # "InProgress" until time is up
        $ctx = New-FailoverContext $w
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'paused'
        $w.answers.AddRange([string[]]@('503', '503', '503'))
        $second = Invoke-TestRun $ctx $w.book
        $second.outcome | Should -Be 'indeterminate'
        $second.message | Should -BeLike '*could not be asked how it went: HTTP 503*'
        $w.answers.Add('Succeeded')
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'does not fail a step because its URL could never be asked' {
        $w = New-Failover -Die $null -Answers '503', '503', '503'
        $ctx = New-FailoverContext $w
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'indeterminate'
        $w.polls | Should -Be 3
        $w.answers.Add('Succeeded')
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
    }

    It 'settles nothing when the first look fails and no time is left' {
        $w = New-Failover -Answers '503'
        $ctx = New-FailoverContext $w
        $ctx.PollSeconds = 7200        # no second look fits
        [void](Invoke-TestRun $ctx $w.book)
        $second = Invoke-TestRun $ctx $w.book
        $second.outcome | Should -Be 'indeterminate'
        $second.message | Should -BeLike '*could not be asked how it went: HTTP 503*'
        # Nor does a job with a short limit stay paused for ever on a 404.
        $w.answers.AddRange([string[]](@('404') * 9))
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'indeterminate'
        $w.acts | Should -Be 1
    }

    It 'settles an operation Azure forgets part way by its check' {
        $w = New-Failover -Die $null -Answers (@('InProgress') + @('404') * 9)
        $ctx = New-FailoverContext $w
        $look = InModuleScope Astromech.Automation { Get-Command Test-AstroPauseFits }
        Mock Test-AstroPauseFits -ModuleName Astromech.Automation { if ($w.polls -ge 2) { $w.region = 'westus' }; & $look @PesterBoundParameters }
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.polls | Should -Be 4        # not the whole time limit
    }

    It 'does not call an unverifiable step done because its URL could never be asked' {
        $w = New-Failover -Die $null -Answers '503', '503', '503'
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility 'irreversible' -Act { Save-AstroOperation -Url $w.url }.GetNewClosure()
        )
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'indeterminate'
        $w.answers.Add('Succeeded')
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
    }

    It 'does not settle a forgotten operation when the Busy block fails (<policy>)' -ForEach @(@{ policy = 'irreversible' }, @{ policy = 'reversible' }) {
        $w = New-Failover -Die $null -Answers (@('InProgress') + @('404') * 9)
        $w.looks = 0
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility $policy -Observe { $w.region }.GetNewClosure() -Desired 'westus' `
                -Busy { $w.looks++; if ($w.looks -eq 1) { return $true }; throw 'HTTP 403' }.GetNewClosure() `
                -Act { $w.acts++; Save-AstroOperation -Url $w.url }.GetNewClosure()
        )
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'indeterminate'
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'indeterminate'
        $w.acts | Should -Be 1
    }

    It 'does not take a Busy block that quietly failed for "idle" (<policy>)' -ForEach @(@{ policy = 'irreversible' }, @{ policy = 'reversible' }) {
        # A cmdlet reports a throttled read without stopping. The block goes on,
        # compares nothing with 'Updating' and says $false.
        $w = New-Failover -Answers '503', '503', '503'
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility $policy -Observe { $w.region }.GetNewClosure() -Desired 'westus' `
                -Busy { $state = Write-Error 'HTTP 429 throttled'; $state -eq 'Updating' } -Act {
                    $w.acts++; Save-AstroOperation -Url $w.url
                    if ($w.acts -eq 1) { throw 'the job was stopped during the wait' }
                }.GetNewClosure()
        )
        [void](Invoke-TestRun $ctx $book 2>$null)
        (Invoke-TestRun $ctx $book 2>$null).outcome | Should -Be 'indeterminate'
        $w.acts | Should -Be 1
        $w.answers.Add('Succeeded')
        (Invoke-TestRun $ctx $book 2>$null).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'rides out a Busy block that fails in passing, with no URL to ask' {
        $w = New-Failover -Die $null
        $w.says = [System.Collections.Generic.Queue[object]]::new([object[]]@($true, 'fail', 'fail', $true, 'fail', $false))
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility 'irreversible' -Observe { $w.region }.GetNewClosure() -Desired 'westus' `
                -Busy {
                    $answer = $w.says.Dequeue()
                    if ($answer -eq 'fail' -and $answer -isnot [bool]) { throw 'HTTP 429' }
                    if (-not $answer) { $w.region = 'westus' }
                    return $answer
                }.GetNewClosure() -Act { $w.acts++ }.GetNewClosure()
        )
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
        $w.says.Count | Should -Be 0
    }

    It 'reports a wrong answer from Busy even while Azure is silent' {
        $w = New-Failover -Die $null -Answers 'InProgress', '503', 'Succeeded'
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility 'irreversible' -Observe { $w.region }.GetNewClosure() -Desired 'westus' `
                -Busy { 'False' } -Act { Save-AstroOperation -Url $w.url }.GetNewClosure()
        )
        $result = Invoke-TestRun $ctx $book
        $result.outcome | Should -Be 'indeterminate'
        $result.message | Should -BeLike '*must return $true or $false*'
    }

    It 'goes on waiting when Busy said "running" and then nobody answers' {
        $w = New-Failover -Die $null -Answers (@('503') * 6 + @('Succeeded'))
        $w.looks = 0
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility 'irreversible' -Observe { $w.region }.GetNewClosure() -Desired 'westus' `
                -Busy { $w.looks++; if ($w.looks -eq 1) { return $true }; throw 'HTTP 429' }.GetNewClosure() `
                -Act { Save-AstroOperation -Url $w.url }.GetNewClosure()
        )
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $w.polls | Should -Be 7
    }

    It 'completes a change that landed although its URL never answered' {
        $w = New-Failover -Die $null -Answers '503', '503', '503'
        $ctx = New-FailoverContext $w
        $real = InModuleScope Astromech.Automation { Get-Command Test-AstroPauseFits }
        Mock Test-AstroPauseFits -ModuleName Astromech.Automation { $w.region = 'westus'; & $real @PesterBoundParameters }
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.polls | Should -Be 3
    }

    It 'believes silence after the same number of looks as the Python CLI' {
        # url, idle, url said running, busy said running -> looks (0: never).
        # The same table is in tests/test_operations.py.
        InModuleScope Astromech.Automation {
            foreach ($row in @(
                @('unknown', $false, $false, $false, 3), @('unknown', $true, $false, $false, 3), @('unknown', $true, $false, $true, 3),
                @('unknown', $false, $false, $true, 0), @('unknown', $true, $true, $false, 0), @('unknown', $false, $true, $false, 0),
                @('gone', $true, $true, $true, 1), @('gone', $false, $true, $false, 3), @('gone', $false, $false, $true, 0),
                @('', $true, $false, $true, 1), @('', $false, $false, $false, 1), @('', $false, $false, $true, 0)
            )) {
                $first = 1..50 | Where-Object { Test-AstroSilenceBelieved $row[0] $_ -Idle:$row[1] -UrlSaidRunning:$row[2] -BusySaidRunning:$row[3] } | Select-Object -First 1
                [int]$first | Should -Be $row[4] -Because "$row"
            }
        }
    }

    It 'does not end a wait because the Busy block fails with the URL' {
        $w = New-Failover -Die $null -Answers 'InProgress', '503', 'Succeeded'
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility 'irreversible' -Observe { $w.region }.GetNewClosure() -Desired 'westus' `
                -Busy { throw 'throttled' } -Act { Save-AstroOperation -Url $w.url }.GetNewClosure()
        )
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
    }

    It 'never strands a step because the lease could not be read once' {
        # Fail each look at the lease in turn.
        $real = InModuleScope Astromech.Automation { Get-Command Test-AstroLockHeld }
        $lock = @{ looks = 0; failOn = 0 }
        Mock Test-AstroLockHeld -ModuleName Astromech.Automation {
            $lock.looks++
            if ($lock.looks -eq $lock.failOn) { throw 'HTTP 503 from table storage' }
            & $real @PesterBoundParameters
        }
        for ($lock.failOn = 1; ; $lock.failOn++) {
            $lock.looks = 0
            $w = New-Failover -Die $null -Answers 'InProgress', 'Succeeded'
            $ctx = New-FailoverContext $w
            $first = Invoke-TestRun $ctx $w.book -WarningAction SilentlyContinue
            if ($lock.looks -lt $lock.failOn) { break }      # every look has had its turn
            if ($first.outcome -ne 'succeeded') {
                $first.message | Should -BeLike '*rejected before anything started (safe to run again)*'
                $w.acts | Should -Be 0
                (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
            }
            $w.acts | Should -Be 1
        }
        $lock.failOn | Should -BeGreaterThan 5
    }

    It 'does not call an unverifiable step done on an unreadable look' {
        $w = New-Failover -Die $null -Answers 'InProgress', 'reset', 'InProgress', 'Succeeded'
        $ctx = New-FailoverContext $w
        $book = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Reversibility 'irreversible' -Act { Save-AstroOperation -Url $w.url }.GetNewClosure()
        )
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $w.polls | Should -Be 4       # waited for Azure's own answer
    }

    It 'ends paused, and says why, when Azure stops answering part way' {
        $w = New-Failover -Die $null -Answers (@('InProgress') + @('503') * 200)
        $ctx = New-FailoverContext $w
        $first = Invoke-TestRun $ctx $w.book
        $first.outcome | Should -Be 'paused'
        $first.message | Should -BeLike '*could not be asked (HTTP 503)*'
        $w.answers.Clear(); $w.answers.Add('Succeeded')
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'settles a URL that never answers after a few looks, not after the whole time limit' {
        $w = New-Failover -Die $null -Answers (@('404') * 9)
        $ctx = New-FailoverContext $w
        $result = Invoke-TestRun $ctx $w.book
        $result.outcome | Should -Be 'failed'
        $result.message | Should -BeLike '*post-condition-failed*'
        $w.polls | Should -Be 3
    }

    It 'lets Act return after saving the URL and does the waiting itself, in one job' {
        $w = New-Failover -Die $null -Answers 'InProgress', 'InProgress', 'Succeeded'
        $ctx = New-FailoverContext $w
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
        $w.polls | Should -Be 3
    }

    It 'pauses and resumes a wait left to it, across jobs' {
        $w = New-Failover -Die $null
        $ctx = New-FailoverContext $w
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'paused'
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'paused'
        $w.answers.Add('Succeeded')
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'waits for a reversible stage that is in flight, and does not run it again' {
        $w = New-Failover -Answers 'InProgress', 'Succeeded' -Policy 'reversible'
        $ctx = New-FailoverContext $w
        [void](Invoke-TestRun $ctx $w.book)
        (Invoke-TestRun $ctx $w.book).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'reads both styles of answer from Azure, and never guesses' {
        InModuleScope Astromech.Automation {
            # Azure-AsyncOperation style: HTTP 200 and a status in the body.
            (Get-AstroArmState 200 '{"status":"Succeeded"}').State | Should -Be 'succeeded'
            (Get-AstroArmState 200 '{"status":"InProgress"}').State | Should -Be 'running'
            (Get-AstroArmState 200 '{"Status":"succeeded"}').State | Should -Be 'succeeded'
            (Get-AstroArmState 200 '{"status":"Canceled"}').State | Should -Be 'failed'
            $failed = Get-AstroArmState 200 '{"status":"Failed","error":{"code":"Conflict","message":"region offline"}}'
            $failed.State | Should -Be 'failed'
            $failed.Detail | Should -Be 'Failed: Conflict: region offline'
            # Location style: 202 while working, then 200 or 204 with no status.
            (Get-AstroArmState 202 '').State | Should -Be 'running'
            (Get-AstroArmState 204 $null).State | Should -Be 'succeeded'
            (Get-AstroArmState 200 '').State | Should -Be 'succeeded'
            (Get-AstroArmState 200 '{"id":"/subscriptions/0/x","properties":{}}').State | Should -Be 'succeeded'
            # Not an answer.
            foreach ($code in 401, 429, 500) { (Get-AstroArmState $code '').State | Should -Be 'unknown' }
            foreach ($code in 404, 410) { (Get-AstroArmState $code '').State | Should -Be 'gone' }
            (Get-AstroArmState 200 '<html>').State | Should -Be 'unknown'
        }
    }

    It 'only ever sends the identity''s token to Azure Resource Manager' {
        InModuleScope Astromech.Automation {
            $ctx = New-AstroContext -InMemory
            { Read-AstroOperation $ctx 'https://evil.example/subscriptions/0/operations/abc' } | Should -Throw '*not an Azure Resource Manager address*'
            { Read-AstroOperation $ctx 'http://management.azure.com/x' } | Should -Throw '*not an Azure Resource Manager address*'
            # A real address gets as far as sign-in, which does not exist on
            # a test machine: so nothing is ever sent from here.
            $env:IDENTITY_ENDPOINT | Should -BeNullOrEmpty
            { Read-AstroOperation $ctx 'https://management.azure.com/subscriptions/0/operations/abc' } | Should -Throw '*no managed identity here*'
        }
    }
}

Describe 'A run the Python CLI started from a set' {
    It 'keeps its set, environment and pause request when a stage is reopened and run here' {
        $ctx = New-TestContext
        $world = New-World
        $world.throwIn = 'rejected'
        $book = New-TestRunbook $world -TagPolicy 'reversible'
        [void](Invoke-TestRun $ctx $book)
        [void](Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'bob')
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'failed'

        $read = {
            param($ctx)
            Get-AstroEntity $ctx $ctx.StateTable (ConvertTo-AstroKeySegment (Get-AstroRunKey 'tag-group' 'run1')) 'run'
        }
        # The columns only the CLI fills in.
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; read = "$read" } {
            $row = & ([scriptblock]::Create($read)) $ctx
            $row.Entity.trip = '42'
            $row.Entity.environment = 'Test'
            $row.Entity.pause_asked_by = 'alice'
            Set-AstroEntity $ctx $ctx.StateTable $row.Entity $row.ETag | Should -BeTrue
        }

        [void](Reset-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'bob' -Reason 'fixed the name')
        $world.throwIn = $null
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'

        $after = InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; read = "$read" } {
            (& ([scriptblock]::Create($read)) $ctx).Entity
        }
        $after.state | Should -Be 'succeeded'
        $after.trip | Should -BeExactly '42'
        $after.environment | Should -BeExactly 'Test'
        $after.pause_asked_by | Should -BeExactly 'alice'
    }
}

Describe 'Irreversible steps are never repeated by themselves' {
    BeforeEach {
        $ctx = New-TestContext
        $world = New-World
        $book = New-TestRunbook $world
        [void](Approve-AstroStage -Context $ctx -RunbookId 'tag-group' -RunId 'run1' -StageId 'tag' -By 'alice')
    }

    It 'stops for a person when an irreversible step throws, and will not run it again' {
        $world.throwIn = 'before'
        $first = Invoke-TestRun $ctx $book
        $first.outcome | Should -Be 'indeterminate'
        $first.message | Should -BeLike '*irreversible step was started but its outcome is unknown*network error before the change*'
        $world.acts.tag | Should -Be 1

        # The fault clears, but the next job still must not act: nobody knows
        # whether the first attempt changed anything.
        $world.throwIn = $null
        $second = Invoke-TestRun $ctx $book
        $second.outcome | Should -Be 'indeterminate'
        $world.acts.tag | Should -Be 1
        $world.acts.tidy | Should -BeNullOrEmpty

        # A person checks, then reopens. Irreversible needs the explicit switch.
        { Reset-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'bob' -Reason 'checked: no change' } |
            Should -Throw '*-ConfirmIrreversible*'
        [void](Reset-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'bob' -Reason 'checked: no change' -ConfirmIrreversible)
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $world.acts.tag | Should -Be 2
        (Get-AstroAudit -Context $ctx -Runbook $book -RunId 'run1' | Where-Object Action -eq 'stage-reopened').By | Should -Be 'bob'
        (Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run1').Ok | Should -BeTrue
    }

    It 'recognises a step that did happen before the error, without acting again' {
        $world.throwIn = 'after'     # the change lands, then the call errors
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'indeterminate'
        $world.throwIn = $null
        # The next job observes the world, sees it is as desired, and completes.
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $world.acts.tag | Should -Be 1
    }

    It 'does not run Act again when the job died after Act returned' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            # Recreate what a dead job leaves: in-progress, with the
            # "Act finished" marker saved, but never marked completed.
            $run = Open-AstroRun $ctx 'tag-group' 'run1' '/subs/1/rg/demo' @{ value = 'new' } 'pipeline 42' @{ Fingerprint = $null; Label = $null; Manifest = @{} }
            $stage = New-AstroStage -Id 'tag' -Gated -Irreversible -Act { }
            $rec = Add-AstroLedgerIntent $ctx $run $stage 1 'old' $null
            $rec = Update-AstroLedger $ctx $rec begin 1
            [void](Update-AstroLedger $ctx $rec token 1 'astromech:sync-done:tag')
        }
        $result = Invoke-TestRun $ctx $book
        $world.acts.tag | Should -BeNullOrEmpty
        ($result.stages | Where-Object id -eq 'tag').state | Should -Be 'completed'
    }

    It 'saves the Azure operation URL the moment Act hands it over, and never starts the step again' {
        # A stage shaped like a Cosmos DB failover: Azure accepts at once and
        # gives back an operation URL, then the job dies during the wait.
        $url = 'https://management.azure.com/subscriptions/0/operations/abc?api-version=2024-11-15'
        $w = @{ region = 'eastus'; acts = 0; die = $true; url = $url }
        $slow = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Irreversible `
                -Observe { $w.region }.GetNewClosure() -Desired 'westus' `
                -Act {
                    $w.acts++
                    # Azure said "202 Accepted": save where to ask, before waiting.
                    Save-AstroOperation -Url $w.url
                    if ($w.die) { throw 'the job was stopped during the wait' }
                    $w.region = 'westus'
                }.GetNewClosure()
        )
        $first = Invoke-TestRun $ctx $slow
        $first.outcome | Should -Be 'indeterminate'
        $first.message | Should -BeLike '*accepted by Azure*'

        # The URL is on the ledger record, with the prefix the Python CLI uses.
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx; url = $url } {
            $rec = Get-AstroLedgerRecord $ctx 'failover' 'run1' 'failover' '/subs/1/rg/demo'
            $rec.state | Should -Be 'in-progress'
            $rec.lro_token | Should -BeExactly "astromech:arm-op:$url"
            Get-AstroSavedOperation $rec.lro_token | Should -BeExactly $url
        }
        # It stays in the ledger: not copied into the audit trail.
        (Get-AstroAudit -Context $ctx -Runbook $slow -RunId 'run1' | Out-String) | Should -Not -BeLike "*operations/abc*"

        # Azure is still working. The next job must not act again, and must
        # not mistake the saved URL for an "Act finished" marker.
        $w.die = $false
        $second = Invoke-TestRun $ctx $slow
        $second.outcome | Should -Be 'indeterminate'
        $second.message | Should -BeLike '*accepted by Azure*'
        $w.acts | Should -Be 1

        # Azure finishes. The next job sees the desired state and completes.
        $w.region = 'westus'
        (Invoke-TestRun $ctx $slow).outcome | Should -Be 'succeeded'
        $w.acts | Should -Be 1
    }

    It 'completes as usual when Act saves a URL and then finishes' {
        $w = @{ region = 'eastus' }
        $slow = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Irreversible -Observe { $w.region }.GetNewClosure() -Desired 'westus' -Act {
                Save-AstroOperation -Url 'https://management.azure.com/operations/1'
                $w.region = 'westus'
            }.GetNewClosure()
        )
        (Invoke-TestRun $ctx $slow).outcome | Should -Be 'succeeded'
    }

    It 'refuses a value that is not an https URL, and saves nothing' {
        foreach ($bad in '', '  ', '/subscriptions/0/operations/abc', 'http://management.azure.com/x', 'https://a b') {
            $c = New-TestContext
            $w = @{ bad = $bad }
            $slow = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
                New-AstroStage -Id 'failover' -Irreversible -Act { Save-AstroOperation -Url $w.bad }.GetNewClosure()
            )
            $result = Invoke-TestRun $c $slow
            $result.outcome | Should -Be 'indeterminate'
            $result.message | Should -BeLike '*needs the https URL*'
            InModuleScope Astromech.Automation -Parameters @{ c = $c } {
                (Get-AstroLedgerRecord $c 'failover' 'run1' 'failover' '/subs/1/rg/demo').lro_token | Should -BeNullOrEmpty
            }
        }
    }

    It 'only works inside Act' {
        { Save-AstroOperation -Url 'https://management.azure.com/operations/1' } | Should -Throw '*only works inside*'
        # ... and not after a stage has finished either.
        $w = @{ region = 'eastus' }
        $slow = New-AstroRunbook -Name 'failover' -Path '' -Stages @(
            New-AstroStage -Id 'failover' -Act { $w.region = 'westus' }.GetNewClosure()
        )
        [void](Invoke-TestRun $ctx $slow)
        { Save-AstroOperation -Url 'https://management.azure.com/operations/1' } | Should -Throw '*only works inside*'
    }

    It 'asks a stage''s Busy block whether the resource is mid-change' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            # What the runner holds while a stage is in hand: the context, the
            # lease keeper, the stage and what its blocks are told.
            $lease = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $keeper = New-AstroKeeper $lease ([timespan]::FromMinutes(5))
            $account = @{ provisioningState = 'Updating' }
            $stage = New-AstroStage -Id 'failover' -Irreversible -Act { } `
                -Busy { param($info) $account.provisioningState -ne 'Succeeded' }.GetNewClosure()
            $S = @{ Ctx = $ctx; Keeper = $keeper; Stage = $stage; StageContext = [pscustomobject]@{ StageId = 'failover' } }

            Test-AstroBusy $S | Should -BeTrue        # Azure is still working
            $account.provisioningState = 'Succeeded'
            Test-AstroBusy $S | Should -BeFalse       # settled

            # No Busy block: "cannot tell" ($null), which is not "idle".
            $S.Stage = New-AstroStage -Id 'plain' -Act { }
            Test-AstroBusy $S | Should -BeNullOrEmpty
            $null -eq (Test-AstroBusy $S) | Should -BeTrue
        }
    }

    It 'refuses a Busy answer that is not $true or $false' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $lease = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $keeper = New-AstroKeeper $lease ([timespan]::FromMinutes(5))
            # 'False' as text counts as true in PowerShell, so it is refused
            # rather than read the wrong way round. So is no answer at all.
            foreach ($block in { 'False' }, { 'Updating' }, { 0 }, { }) {
                $S = @{ Ctx = $ctx; Keeper = $keeper; StageContext = $null
                    Stage = New-AstroStage -Id 'failover' -Act { } -Busy $block }
                { Test-AstroBusy $S } | Should -Throw '*must return $true or $false*'
            }
        }
    }

    It 'will not look once the lease is lost' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $first = Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5))
            $keeper = New-AstroKeeper $first ([timespan]::FromMinutes(5))
            # Another job takes the lease over after it expires.
            $ctx.FakeClock.Utc = $ctx.FakeClock.Utc.AddMinutes(6)
            [void](Lock-AstroResource $ctx '/res' ([timespan]::FromMinutes(5)))
            [void](Invoke-AstroBeat $ctx $keeper -MinimumTtl ([timespan]::FromMinutes(30)))
            $S = @{ Ctx = $ctx; Keeper = $keeper; StageContext = $null
                Stage = New-AstroStage -Id 'failover' -Act { } -Busy { $true } }
            { Test-AstroBusy $S } | Should -Throw '*lease*'
        }
    }

    It 'retries a step the author says never started' {
        $world.throwIn = 'notstarted'
        $first = Invoke-TestRun $ctx $book
        $first.outcome | Should -Be 'failed'
        $first.message | Should -BeLike '*safe to run again*throttled*'
        $world.throwIn = $null
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $world.acts.tag | Should -Be 2
    }

    It 'keeps a step the author says was refused as failed' {
        $world.throwIn = 'rejected'
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'failed'
        $world.throwIn = $null
        $again = Invoke-TestRun $ctx $book
        $again.outcome | Should -Be 'failed'
        $again.message | Should -BeLike '*name taken*'
        $world.acts.tag | Should -Be 1
    }

    It 'fails a stage whose result is not what was desired' {
        $world.value = 'something-else'   # Act sets a value that Desired does not expect
        $result = Invoke-TestRun $ctx $book
        $result.outcome | Should -Be 'failed'
        $result.message | Should -BeLike '*post-condition-failed*'
    }

    It 'simply runs a reversible step again after an error' {
        $world = New-World
        $book = New-TestRunbook $world -TagPolicy 'reversible'
        $ctx = New-TestContext
        [void](Approve-AstroStage -Context $ctx -RunbookId 'tag-group' -RunId 'run1' -StageId 'tag' -By 'alice')
        $world.throwIn = 'before'
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'indeterminate'
        $world.throwIn = $null
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
        $world.acts.tag | Should -Be 2
    }

    It 'refuses to resume when a stage''s policy was changed mid-run' {
        $world.throwIn = 'before'
        [void](Invoke-TestRun $ctx $book)
        $softer = New-TestRunbook $world -TagPolicy 'reversible'   # someone "fixes" it by weakening the policy
        # The code changed too, so accept that first; the policy check still holds.
        [void](Approve-AstroRepin -Context $ctx -Runbook $softer -RunId 'run1' -By 'carol' -Reason 'test')
        $result = Invoke-TestRun $ctx $softer
        $result.outcome | Should -Be 'failed'
        $result.message | Should -BeLike '*policy changed*'
        $world.acts.tag | Should -Be 1
    }
}

Describe 'Errors that a block reports (errors: <preference>)' -ForEach @(@{ preference = 'Continue' }, @{ preference = 'Stop' }) {
    BeforeAll {
        # One irreversible stage with no Observe block, so nothing but Act's
        # own word says whether it worked. 'Continue' is PowerShell's default,
        # and what an Automation job has; the user guide suggests 'Stop'. It is
        # set globally too, because a block made with GetNewClosure reads only
        # that one, and GitHub's pwsh steps set it to 'Stop'.
        $script:PreferenceBefore = $global:ErrorActionPreference
        $global:ErrorActionPreference = $preference
        function Invoke-ActRun {
            param([scriptblock]$Act)
            $ErrorActionPreference = $preference
            $script:ActContext = New-TestContext
            $script:ActBook = New-AstroRunbook -Name 'act' -Path '' -Stages @(
                New-AstroStage -Id 'change' -Reversibility 'irreversible' -Act $Act)
            return Invoke-TestRun $script:ActContext $script:ActBook
        }
    }
    AfterAll { $global:ErrorActionPreference = $script:PreferenceBefore }
    It 'sees an error from a function in another module, which ignores the caller''s preference' {
        $module = New-Module -Name 'FakeAz' { function Set-FakeThing { [CmdletBinding()] param() Write-Error 'refused' } }
        try { (Invoke-ActRun { Set-FakeThing }).outcome | Should -Be 'indeterminate' }
        finally { Remove-Module $module }
    }
    It 'does not take a program''s stderr for an error' {
        $pwsh = (Get-Process -Id $PID).Path
        $result = Invoke-ActRun { & $pwsh -NoProfile -Command '[Console]::Error.WriteLine("just a note"); "done"' }.GetNewClosure()
        $result.outcome | Should -Be 'succeeded'
        # Nor does it reach the audit trail: programs print tokens there.
        (Get-AstroAudit -Context $script:ActContext -Runbook $script:ActBook -RunId 'run1' | Out-String) | Should -Not -BeLike '*just a note*'
        (Get-AstroAudit -Context $script:ActContext -Runbook $script:ActBook -RunId 'run1').After -join "`n" | Should -BeLike '*done*'
    }
    It 'counts an error that Act made from a program''s stderr' {
        $pwsh = (Get-Process -Id $PID).Path
        (Invoke-ActRun {
            $said = & $pwsh -NoProfile -Command '[Console]::Error.WriteLine("quota exceeded"); exit 3' 2>&1
            if ($LASTEXITCODE) { Write-Error -ErrorRecord @($said)[0] }
        }.GetNewClosure()).outcome | Should -Be 'indeterminate'
    }
    It 'does not take an Observe that failed for an answer' {
        $w = @{ region = 'eastus'; acts = 0; looks = 0 }
        $ctx = New-TestContext
        $book = New-AstroRunbook -Name 'act' -Path '' -Stages @(
            New-AstroStage -Id 'change' -Reversibility 'irreversible' -Desired 'westus' -Observe {
                $w.looks++
                if ($w.acts -eq 1 -and -not $w.failed) { $w.failed = $true; Write-Error 'HTTP 429 throttled'; return }
                $w.region
            }.GetNewClosure() -Act { $w.acts++; $w.region = 'westus' }.GetNewClosure()
        )
        $first = Invoke-TestRun $ctx $book 2>$null
        $first.outcome | Should -Be 'indeterminate'
        $first.message | Should -BeLike $(if ($preference -eq 'Stop') { '*429*' } else { '*Observe reported an error but carried on*429*' })
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'     # the next job looks again
        $w.acts | Should -Be 1
    }
    It 'reads what a block printed as PowerShell would: <name>' -ForEach @(
        @{ name = 'a custom object'; block = { [pscustomobject]@{ state = 'on' } }; text = '@{state=on}' }
        @{ name = 'part of an object'; block = { [pscustomobject]@{ a = 1; b = 2 } | Select-Object b }; text = '@{b=2}' }
        @{ name = 'an array in one piece'; block = { , @(1, 2) }; text = '1 2' }
        @{ name = 'several values'; block = { 1; 2 }; text = "1`n2" }
        @{ name = 'nothing at all'; block = { }; text = '' }
        @{ name = 'null'; block = { $null }; text = '' }
        @{ name = 'a number'; block = { 1.5 }; text = '1.5' }
        @{ name = 'a hashtable'; block = { @{ a = 1 } }; text = 'System.Collections.Hashtable' }
    ) {
        InModuleScope Astromech.Automation -Parameters @{ block = $block; text = $text } {
            Invoke-AstroBlock 'it' $block $null | Should -BeExactly $text
        }
    }
    It 'does not take two different objects for the same state' {
        $w = @{ acts = 0 }
        $ctx = New-TestContext
        $book = New-AstroRunbook -Name 'act' -Path '' -Stages @(
            New-AstroStage -Id 'change' -Reversibility 'irreversible' -Desired { [pscustomobject]@{ state = 'on' } } `
                -Observe { [pscustomobject]@{ state = 'off' } } -Act { $w.acts++ }.GetNewClosure())
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'failed'      # Act changed nothing
        $w.acts | Should -Be 1                                          # but it was run
    }
    It 'keeps an array that a block printed in one piece' {
        $w = @{ state = @('old', 'x') }
        $ctx = New-TestContext
        $book = New-AstroRunbook -Name 'act' -Path '' -Stages @(
            New-AstroStage -Id 'change' -Reversibility 'irreversible' -Desired 'a b' `
                -Observe { , $w.state }.GetNewClosure() -Act { $w.state = @('a', 'b') }.GetNewClosure())
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
    }
    It 'does not stop on a program''s stderr, whatever the runbook''s preferences' {
        $pwsh = (Get-Process -Id $PID).Path
        $act = { & $pwsh -NoProfile -Command '[Console]::Error.WriteLine("just a note")' }.GetNewClosure()
        $before = $global:WarningPreference
        try { $global:WarningPreference = 'Stop'; (Invoke-ActRun $act).outcome | Should -Be 'succeeded' }
        finally { $global:WarningPreference = $before }
    }
    It 'does not call it "nothing started" when a check cannot start after Act' {
        $w = @{ acts = 0 }
        $ctx = New-TestContext
        $book = New-AstroRunbook -Name 'act' -Path '' -Stages @(
            New-AstroStage -Id 'change' -Reversibility 'irreversible' -Desired 'new' -Observe {
                if ($w.acts) { Stop-AstroStage -NotStarted 'bash was not found' }; 'old'
            }.GetNewClosure() -Act { $w.acts++ }.GetNewClosure())
        $result = Invoke-TestRun $ctx $book
        $result.outcome | Should -Be 'indeterminate'
        $result.message | Should -BeLike '*bash was not found*'
        $result.message | Should -Not -BeLike '*before anything started*'
    }
    It 'shows a program''s stderr as a warning, not as an error' {
        $pwsh = (Get-Process -Id $PID).Path
        $act = { & $pwsh -NoProfile -Command '[Console]::Error.WriteLine("just a note")' }.GetNewClosure()
        $all = & { Invoke-ActRun $act } *>&1
        @($all | Where-Object { $_ -is [System.Management.Automation.WarningRecord] -and "$_" -eq 'just a note' }).Count | Should -Be 1
        @($all | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] }).Count | Should -Be 0
    }
    It 'keeps what Act printed when Act also reported an error' {
        # -PassThru turns the job log off, so the audit trail is what is looked at.
        [void](Invoke-ActRun { 'tracking id 42'; Write-Error 'refused' } 2>$null)
        (Get-AstroAudit -Context $script:ActContext -Runbook $script:ActBook -RunId 'run1').After -join "`n" | Should -BeLike '*tracking id 42*'
    }
    It 'does not add a program''s stderr to $Error' {
        $pwsh = (Get-Process -Id $PID).Path
        (Invoke-ActRun {
            $global:Error.Clear()
            & $pwsh -NoProfile -Command '[Console]::Error.WriteLine("just a note")'
            if ($global:Error.Count) { throw 'something failed' }
        }.GetNewClosure()).outcome | Should -Be 'succeeded'
    }

    # What differs: with 'Stop' the first error ends the block and is itself the
    # reason that is shown.
    if ($preference -eq 'Stop') {
        It 'does not record a step as done when its first error stopped it' {
            $w = @{ acts = 0; carriedOn = $false }
            $result = Invoke-ActRun { $w.acts++; Write-Error 'update refused'; $w.carriedOn = $true }.GetNewClosure()
            $w.carriedOn | Should -BeFalse
            $result.outcome | Should -Be 'indeterminate'
            $result.message | Should -BeLike '*update refused*'
            (Invoke-TestRun $script:ActContext $script:ActBook).outcome | Should -Be 'indeterminate'
            $w.acts | Should -Be 1
        }
    } else {
        It 'does not record a step as done when a cmdlet in it failed' {
            $w = @{ acts = 0 }
            $result = Invoke-ActRun { $w.acts++; Get-Item 'no-such-drive:/x'; Write-Error 'update refused' }.GetNewClosure()
            $result.outcome | Should -Be 'indeterminate'
            $result.exit_code | Should -Be 3
            $result.message | Should -BeLike '*Act reported an error but carried on*no-such-drive*(and 1 more*'
            # And it is never run again by itself.
            (Invoke-TestRun $script:ActContext $script:ActBook).outcome | Should -Be 'indeterminate'
            $w.acts | Should -Be 1
        }
        It 'accepts an error that Act handled itself' {
            (Invoke-ActRun {
                try { Get-Item 'no-such-drive:/x' -ErrorAction Stop } catch { 'fine' }
                Get-Item 'no-such-drive:/x' -ErrorAction SilentlyContinue
                Get-Item 'no-such-drive:/x' 2>$null
                try { Get-Item 'no-such-drive:/x' -ErrorAction Stop } catch { $_ }   # printed, not reported
                Get-Item 'no-such-drive:/x' 2>&1
            }).outcome | Should -Be 'succeeded'
        }
        It 'says where an error came from' {
            $shown = & { Invoke-ActRun { Get-Item 'no-such-drive:/x' } } 2>&1 | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] }
            "$shown" | Should -BeLike "*no-such-drive*Astromech.Automation.Tests.ps1:*Get-Item 'no-such-drive:/x'*"
            $shown.FullyQualifiedErrorId | Should -BeLike 'DriveNotFound*'
            # And one that the block wrote itself, not a cmdlet it called.
            $shown = & { Invoke-ActRun { Write-Error 'refused' } } 2>&1 | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] }
            "$shown" | Should -BeLike '*refused*Astromech.Automation.Tests.ps1: line *'
        }
        It 'still shows an error when Act throws or stops right after it' {
            foreach ($act in { Write-Error 'the real reason'; throw 'az failed' }, { Write-Error 'the real reason'; Stop-AstroStage -Rejected 'refused' }) {
                $shown = & { Invoke-ActRun $act } 2>&1 | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] }
                "$shown" | Should -BeLike '*the real reason*'
            }
        }
    }
}

Describe 'The three-hour limit' {
    It 'pauses cleanly between stages when the time budget is nearly spent' {
        $ctx = New-TestContext
        $world = New-World
        $w = $world
        $clock = $ctx.FakeClock
        $book = New-AstroRunbook -Name 'long' -Path '' -Stages @(
            # The first stage "takes" two hours (the fake clock jumps).
            New-AstroStage -Id 'one' -MaxMinutes 150 -Act { $w.acts.one = 1; $clock.Utc = $clock.Utc.AddMinutes(120) }.GetNewClosure()
            New-AstroStage -Id 'two' -MaxMinutes 60 -Act { $w.acts.two = 1 }.GetNewClosure()
        )
        $first = Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'r' -ResourceId '/res' -NoHeartbeat -PassThru
        $first.outcome | Should -Be 'paused'
        $first.exit_code | Should -Be 6
        $first.stage | Should -Be 'two'
        $world.acts.two | Should -BeNullOrEmpty

        # A new job has a fresh budget and finishes the run.
        $second = Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'r' -ResourceId '/res' -NoHeartbeat -PassThru
        $second.outcome | Should -Be 'succeeded'
        $world.acts.one | Should -Be 1
        (Test-AstroAudit -Context $ctx -Runbook $book -RunId 'r').Ok | Should -BeTrue
    }
    It 'refuses a stage that could never fit in a job' {
        $ctx = New-TestContext
        $book = New-AstroRunbook -Name 'long' -Path '' -Stages @(New-AstroStage -Id 'one' -MaxMinutes 170 -Act { })
        { Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'r' -ResourceId '/res' -NoHeartbeat -PassThru } |
            Should -Throw '*could never start*'
    }
    It 'starts nothing when the lease cannot be stretched to cover the stage' {
        $ctx = New-TestContext
        $w = New-World
        $book = New-TestRunbook $w
        Mock Set-AstroLock -ModuleName Astromech.Automation { throw 'HTTP 503' }
        $first = Invoke-TestRun $ctx $book -WarningAction SilentlyContinue
        $first.outcome | Should -Be 'paused'
        $first.message | Should -BeLike "*before stage 'show'*could not be stretched*nothing was started*"
        $w.acts.Count | Should -Be 0
    }
    It 'tries again when one attempt to stretch the lease fails' {
        $ctx = New-TestContext
        $w = New-World
        $book = New-TestRunbook $w
        $real = InModuleScope Astromech.Automation { Get-Command Set-AstroLock }
        $faults = @{ left = 1 }
        Mock Set-AstroLock -ModuleName Astromech.Automation {
            if ($faults.left -gt 0) { $faults.left--; throw 'HTTP 503' }
            & $real @PesterBoundParameters
        }
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'waiting-for-approval'   # past 'show', at the gate
        $faults.left | Should -Be 0
        $w.acts.show | Should -Be 1
    }
    It 'stops with lease-lost if a stage overruns and another job takes the resource' {
        $ctx = New-TestContext
        $world = New-World
        $w = $world; $c = $ctx
        $book = New-AstroRunbook -Name 'slow' -Path '' -Stages @(
            New-AstroStage -Id 'one' -MaxMinutes 10 -Observe { $w.tag }.GetNewClosure() -Desired 'done' -Act {
                # The stage overruns its declared 10 minutes; meanwhile another job takes the lease.
                $c.FakeClock.Utc = $c.FakeClock.Utc.AddMinutes(30)
                InModuleScope Astromech.Automation -Parameters @{ c = $c } { [void](Lock-AstroResource $c '/res' ([timespan]::FromMinutes(5))) }
                $w.tag = 'done'
            }.GetNewClosure()
        )
        $result = Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'r' -ResourceId '/res' -NoHeartbeat -PassThru
        $result.outcome | Should -Be 'lease-lost'
        $result.exit_code | Should -Be 3
    }
}

Describe 'Runbook version pin' {
    BeforeEach {
        $ctx = New-TestContext
        $world = New-World
        $book = New-TestRunbook $world -Version '1.0'
        [void](Invoke-TestRun $ctx $book)     # stops at the gate, pinned to 1.0
    }

    It 'keeps the fingerprint of a runbook with no Busy block, and changes it when Busy is added or edited' {
        InModuleScope Astromech.Automation {
            # A runbook with no Busy block must keep the fingerprint it had
            # before -Busy existed, or every run waiting at a gate would stop
            # as "runbook changed". A stage made by the older module had no
            # Busy property at all, so build one like that and compare.
            $plain = New-AstroRunbook -Name 'pinned' -Path '' -Stages @(New-AstroStage -Id 'go' -Act { 'go' })
            $older = New-AstroRunbook -Name 'pinned' -Path '' -Stages @(New-AstroStage -Id 'go' -Act { 'go' })
            $older.Stages[0].PSObject.Properties.Remove('Busy')
            (Get-AstroRunbookVersion $plain).Fingerprint | Should -Be (Get-AstroRunbookVersion $older).Fingerprint
            $busy1 = New-AstroRunbook -Name 'pinned' -Path '' -Stages @(New-AstroStage -Id 'go' -Act { 'go' } -Busy { $true })
            $busy2 = New-AstroRunbook -Name 'pinned' -Path '' -Stages @(New-AstroStage -Id 'go' -Act { 'go' } -Busy { $false })
            $f = (Get-AstroRunbookVersion $busy1).Fingerprint
            $f | Should -Not -Be (Get-AstroRunbookVersion $plain).Fingerprint
            $f | Should -Not -Be (Get-AstroRunbookVersion $busy2).Fingerprint
        }
    }

    It 'gives the same fingerprint for the same runbook, and a new one when a stage''s code changes' {
        InModuleScope Astromech.Automation {
            $a = New-AstroRunbook -Name 'x' -Path '' -Stages @(New-AstroStage -Id 's' -Act { 'one' })
            $b = New-AstroRunbook -Name 'x' -Path '' -Stages @(New-AstroStage -Id 's' -Act { 'one' })
            $c = New-AstroRunbook -Name 'x' -Path '' -Stages @(New-AstroStage -Id 's' -Act { 'two' })
            (Get-AstroRunbookVersion $a).Fingerprint | Should -Be (Get-AstroRunbookVersion $b).Fingerprint
            (Get-AstroRunbookVersion $a).Fingerprint | Should -Not -Be (Get-AstroRunbookVersion $c).Fingerprint
            (Get-AstroRunbookVersion $a).Fingerprint | Should -Match '^[0-9a-f]{64}$'
        }
    }
    It 'hashes the runbook file too, ignoring line-ending differences' {
        InModuleScope Astromech.Automation {
            $unix = Join-Path $TestDrive 'a.ps1'; $win = Join-Path $TestDrive 'b' 'a.ps1'
            New-Item -ItemType Directory (Split-Path $win) | Out-Null
            [IO.File]::WriteAllText($unix, "one`ntwo`n"); [IO.File]::WriteAllText($win, "one`r`ntwo`r`n")
            $stage = New-AstroStage -Id 's' -Act { }
            $u = Get-AstroRunbookVersion (New-AstroRunbook -Name 'x' -Path $unix -Stages $stage)
            $w = Get-AstroRunbookVersion (New-AstroRunbook -Name 'x' -Path $win -Stages $stage)
            $u.Fingerprint | Should -Be $w.Fingerprint
            $u.Sources.Keys | Should -Contain 'a.ps1'
        }
    }
    It 'refuses to continue on changed code, and does nothing' {
        $changed = New-TestRunbook $world -Version '1.1'
        [void](Approve-AstroStage -Context $ctx -Runbook $changed -RunId 'run1' -StageId 'tag' -By 'alice')
        $result = Invoke-TestRun $ctx $changed
        $result.outcome | Should -Be 'runbook-changed'
        $result.exit_code | Should -Be 5
        $result.message | Should -BeLike '*began with 1.0*now 1.1*the version label changed*'
        $world.acts.tag | Should -BeNullOrEmpty
        # Putting the old code back resumes the run.
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'succeeded'
    }
    It 'continues on changed code once an approver accepts the change' {
        $changed = New-TestRunbook $world -Version '1.1'
        [void](Approve-AstroStage -Context $ctx -Runbook $changed -RunId 'run1' -StageId 'tag' -By 'alice')
        $repin = Approve-AstroRepin -Context $ctx -Runbook $changed -RunId 'run1' -By 'carol' -Reason 'hotfix reviewed'
        $repin.Created | Should -BeTrue
        (Invoke-TestRun $ctx $changed).outcome | Should -Be 'succeeded'
        $trail = @(Get-AstroAudit -Context $ctx -Runbook $changed -RunId 'run1')
        ($trail | Where-Object Action -eq 'runbook-repinned').By | Should -Be 'carol'
        (Get-AstroRunStatus -Context $ctx -Runbook $changed -RunId 'run1').RunbookLabel | Should -Be '1.1'
        # A repin is never mistaken for a stage approval.
        { Approve-AstroRepin -Context $ctx -Runbook $changed -RunId 'run1' -By 'carol' -Reason 'again' } | Should -Throw '*has not changed*'
    }
}

Describe 'Audit trail' {
    BeforeEach {
        $ctx = New-TestContext
        $world = New-World
        $book = New-TestRunbook $world
        [void](Approve-AstroStage -Context $ctx -RunbookId 'tag-group' -RunId 'run1' -StageId 'tag' -By 'alice')
    }

    It 'shows a record that was changed after it was written' {
        [void](Invoke-TestRun $ctx $book)
        (Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run1').Ok | Should -BeTrue
        # Someone edits the stored trail: alice becomes mallory.
        $blob = $ctx.Memory.Blobs['tag-group/run1.jsonl']
        $text = [Text.Encoding]::UTF8.GetString($blob.ToArray()).Replace('"alice"', '"mally"')
        $blob.Clear(); $blob.AddRange([Text.Encoding]::UTF8.GetBytes($text))
        $report = Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run1'
        $report.Ok | Should -BeFalse
        $report.Problems | Should -Contain 'record 2 was changed after it was written'
    }

    It 'shows a record that was removed' {
        [void](Invoke-TestRun $ctx $book)
        $blob = $ctx.Memory.Blobs['tag-group/run1.jsonl']
        $lines = [Text.Encoding]::UTF8.GetString($blob.ToArray()).Split("`n", [StringSplitOptions]::RemoveEmptyEntries)
        $kept = ($lines | Where-Object { $_ -notlike '*"sequence": 3,*' }) -join "`n"
        $blob.Clear(); $blob.AddRange([Text.Encoding]::UTF8.GetBytes($kept + "`n"))
        $report = Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run1'
        $report.Ok | Should -BeFalse
        $report.Gaps | Should -Contain 3
    }

    It 'refuses to write the audit to a container that is not immutable' {
        $strict = New-AstroContext -InMemory        # no -AllowMutableAudit
        Initialize-AstroStorage -Context $strict
        $result = Invoke-TestRun $strict $book
        $result.outcome | Should -Be 'indeterminate'
        $result.message | Should -BeLike '*nothing was done*no immutability policy*'
        $world.acts.Count | Should -Be 0
        # With the policy in place, the same run id carries on.
        $strict.Memory.Immutable = $true
        [void](Approve-AstroStage -Context $strict -RunbookId 'tag-group' -RunId 'run1' -StageId 'tag' -By 'alice')
        (Invoke-TestRun $strict $book).outcome | Should -Be 'succeeded'
    }

    It 'catches up a record lost when the audit store failed right after a step acted' {
        # The audit store fails as soon as the irreversible step has acted.
        $w = $world; $c = $ctx
        $book = New-AstroRunbook -Name 'tag-group' -Path '' -Stages @(
            New-AstroStage -Id 'tag' -Gated -Irreversible -Observe { $w.tag }.GetNewClosure() -Desired 'new' -Act {
                $w.acts.tag = 1 + [int]$w.acts.tag; $w.tag = 'new'; $c.Memory.FailAudit = $true
            }.GetNewClosure()
        )
        $first = Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run1' -ResourceId '/res' -NoHeartbeat -PassThru
        $first.outcome | Should -Be 'indeterminate'
        $first.message | Should -BeLike '*its audit record could not be written*'

        # The store comes back. The step is NOT repeated; its record is written late.
        $ctx.Memory.FailAudit = $false
        $ctx.AuditHeads.Clear()
        $second = Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run1' -ResourceId '/res' -NoHeartbeat -PassThru
        $second.outcome | Should -Be 'succeeded'
        $world.acts.tag | Should -Be 1
        $late = Get-AstroAudit -Context $ctx -Runbook $book -RunId 'run1' | Where-Object { $_.Action -eq 'stage-completed' }
        $late.After | Should -BeLike '*recorded late*'
        (Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run1').Ok | Should -BeTrue
    }

    It 'chains correctly when two writers append to the same trail' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            # A second context is a second writer with its own (stale) cache.
            $other = @{} + $ctx; $other.AuditHeads = @{}
            $record = {
                param($action) @{
                    runbook_id = 'deploy'; run_id = 'r'; stage = $null; stage_reversibility = $null; stage_gated = $null
                    action = $action; request_claims = '{}'; human_identity = 'alice'; workload_identity = 'mi'; approval_ref = ''
                    fencing_token = 1; before_state = $null; after_state = $null; rpo_snapshot = $null
                    artifact_digests = @(); native_exit_codes = @(); ledger_ref = 'k'; emitted_at = '2026-01-01T00:00:00.000000+00:00'
                }
            }
            Add-AstroAuditRecord $ctx (& $record 'one') | Should -Be 1
            Add-AstroAuditRecord $other (& $record 'two') | Should -Be 2
            Add-AstroAuditRecord $ctx (& $record 'three') | Should -Be 3     # stale cache: conflict, re-read, retry
            $rows = (Read-AstroAuditTrail $ctx 'deploy' 'r').Rows
            (Test-AstroAuditChain $rows 'deploy' 'r').Ok | Should -BeTrue
        }
    }

    It 'works the same with the audit kept in a table' {
        $tctx = New-TestContext -AuditStore Table
        [void](Approve-AstroStage -Context $tctx -RunbookId 'tag-group' -RunId 'run1' -StageId 'tag' -By 'alice')
        (Invoke-TestRun $tctx $book).outcome | Should -Be 'succeeded'
        $report = Test-AstroAudit -Context $tctx -Runbook $book -RunId 'run1'
        $report.Ok | Should -BeTrue
        $report.Count | Should -BeGreaterThan 6
    }
}

Describe 'Context safety' {
    It 'refuses a connection string that is not a local emulator' {
        { New-AstroContext -ConnectionString 'AccountName=real;AccountKey=AAAA;TableEndpoint=https://real.table.core.windows.net;BlobEndpoint=https://real.blob.core.windows.net' } |
            Should -Throw '*local emulator only*'
    }
    It 'cannot sign in to real Azure from a machine with no managed identity' {
        InModuleScope Astromech.Automation {
            $saved = $env:IDENTITY_ENDPOINT; $env:IDENTITY_ENDPOINT = $null
            try {
                $ctx = New-AstroContext -StorageAccount 'somestorage'
                { Get-AstroBearerToken $ctx } | Should -Throw '*no managed identity here*'
            } finally { $env:IDENTITY_ENDPOINT = $saved }
        }
    }
    It 'needs state, approvals and audit to be separate tables' {
        { New-AstroContext -InMemory -AuditStore Table -AuditTable 'astromech' } | Should -Throw '*must all differ*'
    }
    It 'checks stage and runbook names' {
        { New-AstroStage -Id 'Bad Name' -Act { } } | Should -Throw '*lowercase*'
        { New-AstroStage -Id 'ok' -Desired 'x' -Act { } } | Should -Throw '*needs -Observe*'
        { New-AstroRunbook -Name 'x' -Stages @((New-AstroStage -Id 'a' -Act { }), (New-AstroStage -Id 'a' -Act { })) } | Should -Throw '*twice*'
    }
}

Describe 'A run cannot approve its own gates' {
    BeforeEach {
        $ctx = New-TestContext
        $ctx.SingleIdentity = $false   # as in Azure: runner and approver are two identities
        $world = New-World
        $book = New-TestRunbook $world
    }

    It 'refuses to run when its identity can write approvals' {
        { Invoke-TestRun $ctx $book } | Should -Throw "*can write to the approvals table 'astromechapprovals'*Storage Table Data Reader*"
        $world.acts.show | Should -BeNullOrEmpty
        InModuleScope Astromech.Automation -Parameters @{ Ctx = $ctx } {
            param($Ctx)
            Get-AstroRun $Ctx 'tag-group' 'run1' | Should -BeNullOrEmpty
        }
    }

    It 'runs when its identity can only read approvals' {
        $ctx.Memory.ReadOnlyTables = @('astromechapprovals')
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'waiting-for-approval'
    }

    It 'runs anyway with -AllowSelfApproval, and warns' {
        $result = Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run1' -ResourceId '/subs/1/rg/demo' `
            -Parameters @{ value = 'new' } -NoHeartbeat -PassThru -AllowSelfApproval -WarningVariable warned -WarningAction SilentlyContinue
        $result.outcome | Should -Be 'waiting-for-approval'
        "$warned" | Should -BeLike '*Running anyway (-AllowSelfApproval)*'
    }

    It 'skips the check where there is only one identity' {
        $one = New-TestContext
        $one.SingleIdentity | Should -BeTrue
        (Invoke-TestRun $one $book).outcome | Should -Be 'waiting-for-approval'
    }

    It 'treats a managed identity context as two identities' {
        (New-AstroContext -StorageAccount 'somestorage').SingleIdentity | Should -BeFalse
    }
}

Describe 'Probing the approvals table over REST' {
    BeforeAll {
        # Answer Send-AstroRequest from a list of HTTP statuses, and note each call.
        function Invoke-Probe {
            param([int[]]$Statuses)
            InModuleScope Astromech.Automation -Parameters @{ Statuses = $Statuses } {
                param($Statuses)
                $script:answers = [System.Collections.Generic.Queue[int]]::new([int[]]$Statuses)
                $script:calls = [System.Collections.Generic.List[string]]::new()
                Mock Send-AstroRequest {
                    $script:calls.Add("$Method $Path")
                    return @{ Status = $script:answers.Dequeue(); Headers = @{}; Bytes = [byte[]]@() }
                }
                $ctx = New-AstroContext -StorageAccount 'somestorage'
                try {
                    $writable = Test-AstroTableWritable $ctx 'astromechapprovals'
                    return @{ Writable = $writable; Calls = @($script:calls) }
                } catch {
                    return @{ Error = $_.Exception.Message; Calls = @($script:calls) }
                }
            }
        }
    }

    It 'finds a writer and deletes its probe row' {
        $r = Invoke-Probe 204, 204
        $r.Writable | Should -BeTrue
        $r.Calls[0] | Should -Be 'POST astromechapprovals'
        $r.Calls[1] | Should -BeLike "DELETE astromechapprovals(PartitionKey='%40astromech-write-probe',RowKey='*')"
    }
    It 'finds a reader by its 403' {
        (Invoke-Probe 403).Writable | Should -BeFalse
    }
    It 'creates a missing table, then probes again' {
        $r = Invoke-Probe 404, 204, 204, 204
        $r.Writable | Should -BeTrue
        $r.Calls[1] | Should -Be 'POST Tables'
    }
    It 'cannot write when it cannot even create the missing table' {
        (Invoke-Probe 404, 403).Writable | Should -BeFalse
    }
    It 'stops on any other answer rather than guessing' {
        (Invoke-Probe 500).Error | Should -BeLike '*test writing to table astromechapprovals*500*'
    }
}

Describe 'Four eyes: -RequireDistinctApprover' {
    BeforeEach {
        $ctx = New-TestContext
        $world = New-World
        $book = New-TestRunbook $world
        # Invoke-TestRun starts the run as 'pipeline 42'.
        [void](Invoke-TestRun $ctx $book)
    }

    It 'refuses the person who started the run' {
        { Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'Pipeline 42' -RequireDistinctApprover } |
            Should -Throw '*started this run and cannot also approve it*'
        (Invoke-TestRun $ctx $book).outcome | Should -Be 'waiting-for-approval'
    }
    It 'accepts someone else' {
        (Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'alice' -RequireDistinctApprover).Created | Should -BeTrue
    }
    It 'accepts a list with someone else in it' {
        (Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'pipeline 42, alice' -RequireDistinctApprover).Created | Should -BeTrue
    }
    It 'refuses when it cannot tell who started the run' {
        { Approve-AstroStage -Context $ctx -RunbookId 'tag-group' -RunId 'nosuchrun' -StageId 'tag' -By 'alice' -RequireDistinctApprover } |
            Should -Throw '*does not say who started it*'
    }
    It 'lets the starter approve when it is not asked for' {
        (Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run1' -StageId 'tag' -By 'pipeline 42').Created | Should -BeTrue
    }
}

Describe 'The recorded identity comes from the token' {
    BeforeAll {
        function New-TestJwt {
            param([hashtable]$Claims)
            $encode = { param($o) [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes(($o | ConvertTo-Json -Compress))).TrimEnd('=').Replace('+', '-').Replace('/', '_') }
            return "$(& $encode @{ alg = 'RS256' }).$(& $encode $Claims).signature"
        }
    }

    It 'reads the object and app id from a token' {
        $jwt = New-TestJwt @{ oid = 'o-1'; appid = 'a-1'; tid = 't' }
        InModuleScope Astromech.Automation -Parameters @{ Jwt = $jwt } {
            param($Jwt)
            Get-AstroTokenIdentity $Jwt | Should -Be 'oid o-1, app a-1'
            Get-AstroTokenIdentity 'not-a-jwt' | Should -BeNullOrEmpty
        }
    }

    It 'records the signed-in identity after its label, with a managed identity' {
        $jwt = New-TestJwt @{ oid = 'o-1'; azp = 'a-2' }
        InModuleScope Astromech.Automation -Parameters @{ Jwt = $jwt } {
            param($Jwt)
            Mock Get-AstroBearerToken { $Jwt }
            $ctx = New-AstroContext -StorageAccount 'somestorage' -WorkloadIdentity 'deploy-runner'
            Get-AstroWorkloadIdentity $ctx | Should -Be 'deploy-runner (oid o-1, app a-2)'
        }
    }

    It 'says when the label cannot be checked' {
        InModuleScope Astromech.Automation {
            Mock Get-AstroBearerToken { throw 'no managed identity here' }
            $ctx = New-AstroContext -StorageAccount 'somestorage'
            Get-AstroWorkloadIdentity $ctx | Should -Be 'automation-managed-identity (not verified: no token)'
        }
    }

    It 'keeps the label where there is no token' {
        InModuleScope Astromech.Automation {
            Get-AstroWorkloadIdentity (New-AstroContext -InMemory) | Should -Be 'in-memory'
        }
    }
}
