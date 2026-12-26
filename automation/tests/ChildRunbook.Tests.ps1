# Pester tests for New-AstroRunbookStage: a stage that runs another runbook,
# of any type, as its own Automation job and waits for it.
#
# Run them with:   Invoke-Pester -Path automation/tests/ChildRunbook.Tests.ps1
#
# Nothing here touches Azure. The context's ArmClient stands in for Azure
# Resource Manager: a small fake Automation account that keeps its jobs in a
# hashtable. Each test sets what a job's status should be when it is read,
# and counts how many jobs were created, because the promise under test is
# "never a second child job for the same attempt".

BeforeAll {
    Import-Module (Join-Path $PSScriptRoot '..' 'Astromech.Automation' 'Astromech.Automation.psd1') -Force

    $script:Account = '/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/ops/providers/Microsoft.Automation/automationAccounts/ops-aa'

    # A fake Automation account. $Azure.Jobs: job name -> @{ Body; Reads }.
    # $Azure.Status: a script block given the job and how many times it has
    # been read, returning the status to report. $Azure.CreateAnswer: the
    # HTTP status the next create returns (201 by default); $Azure.CreateLands
    # says whether a create that does not answer 201 still made the job.
    function New-FakeAzure {
        $azure = @{
            Jobs         = @{}
            Creates      = 0
            Status       = { param($job, $reads) 'Completed' }
            Exception    = $null
            CreateAnswer = 201
            CreateLands  = $false
            ReadAnswer   = $null
        }
        return $azure
    }

    # The ArmClient script block for a fake account (see New-AstroContext).
    function New-FakeArmClient {
        param($Azure)
        # The closure below cannot see this file's $script: variables, so
        # hand it the account id as a local.
        $account = $script:Account
        return {
            param($Method, $Url, $Body)
            $uri = [uri]$Url
            $path = $uri.AbsolutePath
            if (-not $path.StartsWith("$account/jobs/")) { return @{ StatusCode = 400; Content = '{"error":{"code":"BadPath"}}' } }
            if ($uri.Query -notmatch 'api-version=') { return @{ StatusCode = 400; Content = '' } }
            $name = $path.Split('/')[-1]
            if ($Method -eq 'PUT') {
                $Azure.Creates++
                $answer = $Azure.CreateAnswer
                if ($answer -in 200, 201 -or $Azure.CreateLands) {
                    $Azure.Jobs[$name] = @{ Body = ($Body | ConvertFrom-Json -AsHashtable); Reads = 0 }
                }
                if ($answer -in 200, 201) { return @{ StatusCode = $answer; Content = '{"properties":{"status":"New"}}' } }
                return @{ StatusCode = $answer; Content = '{"error":{"code":"Refused","message":"no such runbook"}}' }
            }
            # GET
            if ($Azure.ReadAnswer) { return @{ StatusCode = $Azure.ReadAnswer; Content = '' } }
            if (-not $Azure.Jobs.ContainsKey($name)) { return @{ StatusCode = 404; Content = '{"error":{"code":"NotFound"}}' } }
            $job = $Azure.Jobs[$name]
            $job.Reads++
            $status = & $Azure.Status $job $job.Reads
            $props = @{ status = $status; jobId = $name }
            if ($Azure.Exception) { $props.exception = $Azure.Exception }
            return @{ StatusCode = 200; Content = (@{ name = $name; properties = $props } | ConvertTo-Json -Compress) }
        }.GetNewClosure()
    }

    # An in-memory store wired to a fake account.
    function New-ChildContext {
        param($Azure)
        $ctx = New-AstroContext -InMemory -AllowMutableAudit -ArmClient (New-FakeArmClient $Azure)
        Initialize-AstroStorage -Context $ctx
        return $ctx
    }

    function Invoke-ChildRun {
        param($Ctx, $Runbook, [string]$RunId = 'run1', [hashtable]$Parameters = @{ region = 'westeurope' })
        return Invoke-AstroRunbook -Context $Ctx -Runbook $Runbook -RunId $RunId -ResourceId '/subs/1/rg/demo' `
            -Parameters $Parameters -NoHeartbeat -PassThru
    }

    # The record of a stage in the ledger, read the way the runner reads it.
    function Get-StageRecord {
        param($Ctx, [string]$Stage = 'child', [string]$RunId = 'run1', [string]$Runbook = 'parent')
        InModuleScope Astromech.Automation -Parameters @{ c = $Ctx; s = $Stage; r = $RunId; b = $Runbook } {
            param($c, $s, $r, $b)
            Get-AstroLedgerRecord $c $b $r $s '/subs/1/rg/demo'
        }
    }
}

Describe 'New-AstroRunbookStage: declaring it' {
    It 'needs an Automation account id' {
        $saved = $env:ASTROMECH_AUTOMATION_ACCOUNT_ID
        $env:ASTROMECH_AUTOMATION_ACCOUNT_ID = $null
        try { { New-AstroRunbookStage -Id 'child' -Runbook 'Child-Py' } | Should -Throw '*Automation account*' }
        finally { $env:ASTROMECH_AUTOMATION_ACCOUNT_ID = $saved }
    }
    It 'refuses an id that is not an Automation account' {
        { New-AstroRunbookStage -Id 'child' -Runbook 'Child-Py' -AutomationAccountId '/subscriptions/1/resourceGroups/x/providers/Microsoft.Storage/storageAccounts/y' } |
            Should -Throw '*resource id*'
    }
    It 'refuses a runbook name Automation would not accept' {
        { New-AstroRunbookStage -Id 'child' -Runbook '9-bad name' -AutomationAccountId $script:Account } | Should -Throw '*not a runbook name*'
    }
    It 'refuses a parameter value that cannot be sent as text' {
        { New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Parameters @{ x = @(1, 2) } } |
            Should -Throw "*parameter 'x'*"
    }
    It 'takes the account from ASTROMECH_AUTOMATION_ACCOUNT_ID' {
        $saved = $env:ASTROMECH_AUTOMATION_ACCOUNT_ID
        $env:ASTROMECH_AUTOMATION_ACCOUNT_ID = $script:Account
        try { (New-AstroRunbookStage -Id 'child' -Runbook 'Child').Child.Account | Should -BeExactly $script:Account }
        finally { $env:ASTROMECH_AUTOMATION_ACCOUNT_ID = $saved }
    }
    It 'pins the child runbook, the account, -RunOn and the parameters' {
        $make = { param($stage) New-AstroRunbook -Name 'parent' -Path '' -Stages @($stage) }
        $base = & $make (New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Parameters @{ a = '1' })
        $fingerprint = { param($rb) InModuleScope Astromech.Automation -Parameters @{ rb = $rb } { param($rb) (Get-AstroRunbookVersion $rb).Fingerprint } }
        $first = & $fingerprint $base
        (& $fingerprint (& $make (New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Parameters @{ a = '1' }))) | Should -BeExactly $first
        (& $fingerprint (& $make (New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Parameters @{ a = '2' }))) | Should -Not -Be $first
        (& $fingerprint (& $make (New-AstroRunbookStage -Id 'child' -Runbook 'Other' -AutomationAccountId $script:Account -Parameters @{ a = '1' }))) | Should -Not -Be $first
        (& $fingerprint (& $make (New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Parameters @{ a = '1' } -RunOn 'workers'))) | Should -Not -Be $first
    }
}

Describe 'New-AstroRunbookStage: running a child job' {
    It 'creates one job with the parameters and waits for it to complete' {
        $azure = New-FakeAzure
        $azure.Status = { param($job, $reads) if ($reads -lt 3) { 'Running' } else { 'Completed' } }
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Runbook 'Child-Py' -AutomationAccountId $script:Account -RunOn 'linux-workers' `
                -Parameters @{ region = { $args[0].Parameters['region'] }; count = 3; dry = $false }
        )
        $result = Invoke-ChildRun $ctx $rb
        $result.outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 1
        $job = @($azure.Jobs.Values)[0]
        $job.Body.properties.runbook.name | Should -BeExactly 'Child-Py'
        $job.Body.properties.runOn | Should -BeExactly 'linux-workers'
        $job.Body.properties.parameters.region | Should -BeExactly 'westeurope'
        $job.Body.properties.parameters.count | Should -BeExactly '3'
        $job.Body.properties.parameters.dry | Should -BeExactly 'False'
        # The job's name is a GUID, and it is kept on the ledger record.
        $name = @($azure.Jobs.Keys)[0]
        [guid]::Parse($name) | Should -Not -BeNullOrEmpty
        (Get-StageRecord $ctx).lro_token | Should -BeLike "*/jobs/$name`?api-version=*"
    }

    It 'starts no job when a parameter cannot be worked out, and may be run again' {
        $azure = New-FakeAzure
        $ctx = New-ChildContext $azure
        $fails = @{ left = 1 }
        $book = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Irreversible -Parameters @{
                region = { if ($fails.left-- -gt 0) { Write-Error 'HTTP 429' }; 'westeurope' }.GetNewClosure() })
        $first = Invoke-ChildRun $ctx $book 2>$null
        $first.outcome | Should -Be 'failed'
        $first.message | Should -BeLike "*safe to run again*parameter 'region' could not be worked out*429*"
        (Invoke-ChildRun $ctx $book).outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 1
    }
    It 'is not stranded by a parameter that checks the lease and cannot' {
        $azure = New-FakeAzure
        $ctx = New-ChildContext $azure
        $real = InModuleScope Astromech.Automation { Get-Command Test-AstroLockHeld }
        $lock = @{ fail = $false; failed = $false }
        Mock Test-AstroLockHeld -ModuleName Astromech.Automation {
            if ($lock.fail) { $lock.fail = $false; throw 'HTTP 503' }
            & $real @PesterBoundParameters
        }
        $book = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Irreversible -Parameters @{
                region = { if (-not $lock.failed) { $lock.failed = $true; $lock.fail = $true }; $args[0].EnsureLease(); 'westeurope' }.GetNewClosure() })
        (Invoke-ChildRun $ctx $book).message | Should -BeLike '*safe to run again*'
        (Invoke-ChildRun $ctx $book).outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 1
    }
    It 'shows an error in a parameter once, with where it came from' {
        $ctx = New-ChildContext (New-FakeAzure)
        $book = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Parameters @{ region = { Write-Error 'refused' } })
        # The default, as in an Automation job. With 'Stop' (GitHub's pwsh steps)
        # the error would be thrown, and there would be nothing to show.
        $before = $global:ErrorActionPreference
        try { $global:ErrorActionPreference = 'Continue'; $all = & { Invoke-ChildRun $ctx $book } 2>&1 }
        finally { $global:ErrorActionPreference = $before }
        $shown = "$($all | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] })"
        $shown | Should -BeLike '*refused*ChildRunbook.Tests.ps1: line *'
        $shown | Should -Not -BeLike '*Show-AstroBlockError*'
    }
    It 'is never stranded because the lease could not be read once' {
        $real = InModuleScope Astromech.Automation { Get-Command Test-AstroLockHeld }
        $lock = @{ looks = 0; failOn = 0 }
        Mock Test-AstroLockHeld -ModuleName Astromech.Automation {
            $lock.looks++
            if ($lock.looks -eq $lock.failOn) { throw 'HTTP 503 from table storage' }
            & $real @PesterBoundParameters
        }
        for ($lock.failOn = 1; ; $lock.failOn++) {
            $lock.looks = 0
            $azure = New-FakeAzure
            $ctx = New-ChildContext $azure
            $book = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
                New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account -Irreversible)
            [void](Invoke-ChildRun $ctx $book -WarningAction SilentlyContinue)
            if ($lock.looks -lt $lock.failOn) { break }      # every look has had its turn
            (Invoke-ChildRun $ctx $book).outcome | Should -Be 'succeeded' -Because "look $($lock.failOn) failed"
            $azure.Creates | Should -Be 1
        }
        $lock.failOn | Should -BeGreaterThan 5
    }
    It 'runs the child in Azure (empty runOn) when -RunOn is left out' {
        $azure = New-FakeAzure
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account)
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        @($azure.Jobs.Values)[0].Body.properties.runOn | Should -BeExactly ''
    }

    It 'pauses while the child job is still running, then reconnects to the same job' {
        $azure = New-FakeAzure
        $azure.Status = { param($job, $reads) 'Running' }
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Gated -Irreversible -Runbook 'Child' -AutomationAccountId $script:Account -MaxMinutes 2
            New-AstroStage -Id 'after' -Act { 'after ran' }
        )
        Approve-AstroStage -Context $ctx -RunbookId 'parent' -RunId 'run1' -StageId 'child' -By 'alice'
        $first = Invoke-ChildRun $ctx $rb
        $first.outcome | Should -Be 'paused'
        $first.message | Should -BeLike '*child job is Running*'
        ($first.stages | Where-Object id -eq 'after').state | Should -Be 'not-started'

        # The child finishes while no job is watching it.
        $azure.Status = { param($job, $reads) 'Completed' }
        $second = Invoke-ChildRun $ctx $rb
        $second.outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 1
    }

    It 'fails the stage when the child job fails, with the job''s exception' {
        $azure = New-FakeAzure
        $azure.Status = { param($job, $reads) 'Failed' }
        $azure.Exception = 'KeyError: region'
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account)
        $result = Invoke-ChildRun $ctx $rb
        $result.outcome | Should -Be 'failed'
        $result.message | Should -BeLike '*child job Failed: KeyError: region*'
        # Failed is final: running again does not start another job.
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'failed'
        $azure.Creates | Should -Be 1
    }

    It 'fails the stage when the child job is stopped' {
        $azure = New-FakeAzure
        $azure.Status = { param($job, $reads) 'Stopped' }
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account)
        (Invoke-ChildRun $ctx $rb).message | Should -BeLike '*child job was Stopped*'
    }

    It 'stops for a person when the child job is suspended, then carries on once it completes' {
        $azure = New-FakeAzure
        $azure.Status = { param($job, $reads) 'Suspended' }
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Irreversible -Runbook 'Child' -AutomationAccountId $script:Account
        )
        $first = Invoke-ChildRun $ctx $rb
        $first.outcome | Should -Be 'indeterminate'
        $first.message | Should -BeLike '*Suspended*Resume or stop it*'
        (Get-StageRecord $ctx).state | Should -Be 'in-progress'

        # A person resumes the job and it completes.
        $azure.Status = { param($job, $reads) 'Completed' }
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 1
    }

    It 'lets Observe have the last word once the job completes' {
        $azure = New-FakeAzure
        $world = @{ value = 'old' }
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account `
                -Observe { $world.value }.GetNewClosure() -Desired 'new'
        )
        # The job "completes" but the world did not change: the stage fails.
        $result = Invoke-ChildRun $ctx $rb
        $result.outcome | Should -Be 'failed'
        $result.message | Should -BeLike '*post-condition*'
    }

    It 'starts no job when Observe already shows the desired state' {
        $azure = New-FakeAzure
        $world = @{ value = 'new' }
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Irreversible -Runbook 'Child' -AutomationAccountId $script:Account `
                -Observe { $world.value }.GetNewClosure() -Desired 'new'
        )
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 0
    }

    It 'waits for the job to end even when Observe already shows the desired state' {
        # The child job changes the world early, then keeps working. The next
        # stage must not start until the job has ended.
        $azure = New-FakeAzure
        $world = @{ value = 'old' }
        $azure.Status = { param($job, $reads) $world.value = 'new'; if ($reads -lt 2) { 'Running' } else { 'Completed' } }.GetNewClosure()
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account `
                -Observe { $world.value }.GetNewClosure() -Desired 'new'
        )
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        @($azure.Jobs.Values)[0].Reads | Should -Be 2
    }
}

Describe 'New-AstroRunbookStage: when creating the job goes wrong' {
    It 'treats a refused create as "nothing started": safe to run again once fixed' {
        $azure = New-FakeAzure
        $azure.CreateAnswer = 404
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Irreversible -Runbook 'Child' -AutomationAccountId $script:Account
        )
        $first = Invoke-ChildRun $ctx $rb
        $first.outcome | Should -Be 'failed'
        $first.message | Should -BeLike '*safe to run again*refused to create*no such runbook*'
        (Get-StageRecord $ctx).state | Should -Be 'intended'

        # The runbook is published; the same run id now creates the job.
        $azure.CreateAnswer = 201
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        $azure.Jobs.Count | Should -Be 1
    }

    It 'never creates a second job for an irreversible stage when it cannot tell whether the create landed' {
        $azure = New-FakeAzure
        $azure.CreateAnswer = 500
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Irreversible -Runbook 'Child' -AutomationAccountId $script:Account
        )
        $first = Invoke-ChildRun $ctx $rb
        $first.outcome | Should -Be 'indeterminate'
        $first.message | Should -BeLike '*whether it exists is not known*'

        # Azure has no such job, and still nothing is created again.
        $azure.CreateAnswer = 201
        $second = Invoke-ChildRun $ctx $rb
        $second.outcome | Should -Be 'indeterminate'
        $second.message | Should -BeLike '*no such Automation job*Reset-AstroStage -ConfirmIrreversible*'
        $azure.Creates | Should -Be 1
    }

    It 'reconnects to a job whose create did land, without creating it again' {
        $azure = New-FakeAzure
        $azure.CreateAnswer = 500
        $azure.CreateLands = $true
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Irreversible -Runbook 'Child' -AutomationAccountId $script:Account
        )
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'indeterminate'
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 1
    }

    It 'creates the job under its saved name when a reversible stage is tried again' {
        $azure = New-FakeAzure
        $azure.CreateAnswer = 500
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account)
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'indeterminate'
        $saved = (Get-StageRecord $ctx).lro_token

        $azure.CreateAnswer = 201
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        # Same name both times: the second create used the saved one.
        $azure.Jobs.Count | Should -Be 1
        $saved | Should -BeLike "*/jobs/$(@($azure.Jobs.Keys)[0])?*"
    }

    It 'stops without creating again when the job cannot be read' {
        $azure = New-FakeAzure
        $azure.ReadAnswer = 403
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(New-AstroRunbookStage -Id 'child' -Runbook 'Child' -AutomationAccountId $script:Account)
        $first = Invoke-ChildRun $ctx $rb
        $first.outcome | Should -Be 'indeterminate'
        $first.message | Should -BeLike '*could not be read*HTTP 403*'
        # A reversible stage tries again, finds it still cannot read the job, and stops.
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'indeterminate'
        $azure.Creates | Should -Be 1

        # Once the identity can read jobs, the run finishes.
        $azure.ReadAnswer = $null
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        $azure.Creates | Should -Be 1
    }

    It 'starts a new job after a person reopens an irreversible stage' {
        $azure = New-FakeAzure
        $azure.Status = { param($job, $reads) 'Failed' }
        $ctx = New-ChildContext $azure
        $rb = New-AstroRunbook -Name 'parent' -Path '' -Stages @(
            New-AstroRunbookStage -Id 'child' -Irreversible -Runbook 'Child' -AutomationAccountId $script:Account
        )
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'failed'
        Reset-AstroStage -Context $ctx -RunbookId 'parent' -RunId 'run1' -StageId 'child' -By 'alice' -Reason 'fixed the parameter' -ConfirmIrreversible | Out-Null
        $azure.Status = { param($job, $reads) 'Completed' }
        (Invoke-ChildRun $ctx $rb).outcome | Should -Be 'succeeded'
        $azure.Jobs.Count | Should -Be 2
    }
}

Describe 'Reading an Automation job''s status' {
    It 'maps every job status the REST API lists' {
        InModuleScope Astromech.Automation {
            $read = { param($status) (Get-AstroJobState 200 (@{ properties = @{ status = $status } } | ConvertTo-Json -Compress)).State }
            & $read 'Completed' | Should -Be 'succeeded'
            foreach ($s in 'Failed', 'Stopped', 'Failed, waiting for resources') { & $read $s | Should -Be 'failed' }
            foreach ($s in 'Suspended', 'Blocked', 'Disconnected') { & $read $s | Should -Be 'stuck' }
            foreach ($s in 'New', 'Activating', 'Running', 'Resuming', 'Suspending', 'Stopping', 'Removing') { & $read $s | Should -Be 'running' }
            (Get-AstroJobState 404 '').State | Should -Be 'gone'
            (Get-AstroJobState 500 '').State | Should -Be 'unknown'
            (Get-AstroJobState 200 'not json').State | Should -Be 'unknown'
            (Get-AstroJobState 200 '{"properties":{}}').State | Should -Be 'unknown'
        }
    }
    It 'tells a job URL from an async operation URL' {
        InModuleScope Astromech.Automation {
            Test-AstroJobUrl 'https://management.azure.com/subscriptions/1/resourceGroups/g/providers/Microsoft.Automation/automationAccounts/a/jobs/x?api-version=1' | Should -BeTrue
            Test-AstroJobUrl 'https://management.azure.com/subscriptions/1/providers/Microsoft.DocumentDB/locations/x/operationsStatus/y?api-version=1' | Should -BeFalse
        }
    }
    It 'never sends the identity''s token anywhere but Resource Manager' {
        InModuleScope Astromech.Automation {
            $ctx = New-AstroContext -InMemory
            { Send-AstroArmRequest $ctx 'GET' 'https://evil.example/subscriptions/1/jobs/x' } | Should -Throw '*not an Azure Resource Manager address*'
        }
    }
}

Describe 'The child-runbook sample' {
    BeforeAll {
        # The sample says "Import-Module Astromech.Automation": let that find
        # the module in this repo.
        $script:OldModulePath = $env:PSModulePath
        $env:PSModulePath = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path + [System.IO.Path]::PathSeparator + $env:PSModulePath
        $script:Sample = Join-Path $PSScriptRoot '..' '..' 'samples' 'automation' 'child-runbook' 'Child-Runbook.ps1'
    }
    AfterAll { $env:PSModulePath = $script:OldModulePath }

    It 'starts the Python child, waits at the gate, then starts the PowerShell 5.1 child' {
        $azure = New-FakeAzure
        $ctx = New-ChildContext $azure
        $first = & $script:Sample -RunId 'child-1' -AutomationAccountId $script:Account -Message 'hi' -Context $ctx
        ($first | Select-Object -Last 1) | Should -BeLike '*"outcome":"waiting-for-approval"*'
        @($azure.Jobs.Values).Body.properties.runbook.name | Should -Be @('Astro-Child-Py')

        Approve-AstroStage -Context $ctx -RunbookId 'child-runbook' -RunId 'child-1' -StageId 'ps51-child' -By 'alice'
        $second = & $script:Sample -RunId 'child-1' -AutomationAccountId $script:Account -Message 'hi' -Context $ctx
        ($second | Select-Object -Last 1) | Should -BeLike '*"outcome":"succeeded"*'
        $azure.Creates | Should -Be 2
        $ps51 = @($azure.Jobs.Values) | Where-Object { $_.Body.properties.runbook.name -eq 'Astro-Child-PS51' }
        $ps51.Body.properties.parameters.Message | Should -BeExactly 'hi'
    }
}
