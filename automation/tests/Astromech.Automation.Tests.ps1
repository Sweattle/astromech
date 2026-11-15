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
        param($Ctx, $Runbook, [string]$RunId = 'run1', [hashtable]$Inputs = @{ value = 'new' }, [int]$Budget = 165)
        return Invoke-AstroRunbook -Context $Ctx -Runbook $Runbook -RunId $RunId -ResourceId '/subs/1/rg/demo' `
            -Inputs $Inputs -StartedBy 'pipeline 42' -TimeBudgetMinutes $Budget -NoHeartbeat -PassThru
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

    It 'refuses a run id reused for other inputs' {
        [void](Invoke-TestRun $ctx $book)
        { Invoke-TestRun $ctx $book -Inputs @{ value = 'different' } } | Should -Throw '*different inputs*'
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
