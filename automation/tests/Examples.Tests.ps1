# Pester tests for the sample runbooks in samples/automation.
#
# Run them with:   Invoke-Pester -Path automation/tests
#
# Each sample is run for real, as a script, the way Azure Automation would
# run it: job 1 to the gate, an approval, then job 2 with the same run id.
#
# NOTHING here touches Azure. Astromech's state is kept in memory
# (New-AstroContext -InMemory), and every Az command a sample calls is
# replaced by a stand-in function defined below. PowerShell picks a function
# before a cmdlet of the same name, so even on a machine that has the Az
# modules installed and signed in, the real cmdlets are never reached.

BeforeAll {
    Import-Module (Join-Path $PSScriptRoot '..' 'Astromech.Automation' 'Astromech.Automation.psd1') -Force
    $script:Samples = Join-Path $PSScriptRoot '..' '..' 'samples' 'automation'

    # The samples say "Import-Module Astromech.Automation", by name, as they
    # would in Azure. Put the repo's automation folder on the module path so
    # that name is found here too.
    $script:OldModulePath = $env:PSModulePath
    $env:PSModulePath = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path + [System.IO.Path]::PathSeparator + $env:PSModulePath

    # A fresh in-memory store with its tables and container made.
    # Its OperationReader stands in for Azure when Astromech asks about a
    # saved operation URL (the Cosmos sample): "InProgress" while the pretend
    # failover is pending, "Succeeded" once it has finished.
    function New-TestContext {
        $ctx = New-AstroContext -InMemory -AllowMutableAudit -OperationReader {
            param($url)
            $global:FakeAzure.Calls.Add('GET operation')
            Step-FakeAzure
            $status = if ($global:FakeAzure.Pending) { 'InProgress' } else { 'Succeeded' }
            return @{ StatusCode = 200; Content = "{`"status`":`"$status`"}" }
        }
        Initialize-AstroStorage -Context $ctx
        return $ctx
    }

    # Run one job of a sample. Returns @{ Summary; Lines; Error }:
    #   Summary  the ASTROMECH_SUMMARY line, parsed.
    #   Lines    everything the job printed.
    #   Error    the error the job ended with, if it ended in error (a sample
    #            does that on purpose for "failed", so Automation shows Failed).
    function Invoke-Sample {
        param([string]$Script, [hashtable]$Params)
        $lines = [System.Collections.Generic.List[string]]::new()
        $failure = $null
        try { & (Join-Path $script:Samples $Script) @Params | ForEach-Object { $lines.Add([string]$_) } }
        catch { $failure = $_ }
        $last = $lines | Where-Object { $_.StartsWith('ASTROMECH_SUMMARY ') } | Select-Object -Last 1
        $summary = if ($last) { $last.Substring('ASTROMECH_SUMMARY '.Length) | ConvertFrom-Json } else { $null }
        return @{ Summary = $summary; Lines = $lines; Error = $failure }
    }

    # ---- Stand-ins for Azure --------------------------------------------- #
    # $global:FakeAzure is the pretend cloud. Tests set it up, the stand-ins
    # read and change it, and "Calls" records every request made.

    function global:Connect-AzAccount { $global:FakeAzure.Calls.Add('connect') }

    # Stand-ins for the tag sample (Az.Resources).
    function global:Get-AzResourceGroup {
        param($Id)
        [pscustomobject]@{ ResourceGroupName = 'demo-group'; Location = 'westus' }
    }
    function global:Get-AzTag {
        param($ResourceId)
        [pscustomobject]@{ Properties = [pscustomobject]@{ TagsProperty = $global:FakeAzure.Tags } }
    }
    function global:Update-AzTag {
        param($ResourceId, $Tag, $Operation)
        $global:FakeAzure.Calls.Add("tag $Operation")
        foreach ($name in $Tag.Keys) { $global:FakeAzure.Tags[$name] = $Tag[$name] }
    }

    # Time passing in the pretend cloud. Every look at it (a GET of the
    # account, or of the operation URL) counts down "MovesAfter": when it
    # reaches zero a started failover "finishes".
    function global:Step-FakeAzure {
        $azure = $global:FakeAzure
        if ($azure.Pending) {
            if ($azure.MovesAfter -le 0) {
                $azure.Regions = $azure.Pending; $azure.Pending = $null; $azure.State = 'Succeeded'
            } else { $azure.MovesAfter-- }
        }
    }

    # Stand-in for Azure Resource Manager (Az.Accounts), for the Cosmos sample.
    #   GET   returns the pretend account.
    #   POST  starts a failover, or answers with the status in "PostStatus".
    #         A 202 carries an Azure-AsyncOperation header, as the real one
    #         does. With "DieAfterPost" set, the failover is accepted and
    #         then the call throws, once: what a job sees when it is cut off
    #         before Azure's answer reaches it.
    function global:Invoke-AzRestMethod {
        param($Method, $Path, $Payload)
        $azure = $global:FakeAzure
        $azure.Calls.Add("$Method $($Path.Split('?')[0].Split('/')[-1])")
        if ($Method -eq 'POST') {
            if ($azure.PostStatus -ne 202) { return [pscustomobject]@{ StatusCode = $azure.PostStatus; Content = 'no' } }
            # Remember the order asked for; the move itself happens later.
            $azure.Pending = @(($Payload | ConvertFrom-Json).failoverPolicies |
                Sort-Object failoverPriority | ForEach-Object { $_.locationName })
            $azure.State = 'Updating'
            if ($azure.DieAfterPost) { $azure.DieAfterPost = $false; throw 'the connection dropped before Azure answered' }
            # Real response headers, so the sample reads them the real way.
            $headers = [System.Net.Http.HttpResponseMessage]::new().Headers
            if (-not $azure.NoOperationHeader) {
                [void]$headers.TryAddWithoutValidation('Azure-AsyncOperation',
                    'https://management.azure.com/subscriptions/0000/providers/Microsoft.DocumentDB/locations/westus/operationsStatus/op1?api-version=2024-11-15')
            }
            return [pscustomobject]@{ StatusCode = 202; Content = ''; Headers = $headers }
        }
        Step-FakeAzure
        $policies = for ($i = 0; $i -lt $azure.Regions.Count; $i++) {
            @{ locationName = $azure.Regions[$i]; failoverPriority = $i }
        }
        $account = @{ properties = @{
            failoverPolicies = @($policies)
            writeLocations = @(@{ locationName = $azure.Regions[0] })
            enableMultipleWriteLocations = $azure.MultiWrite
            provisioningState = $azure.State
        } }
        return [pscustomobject]@{ StatusCode = 200; Content = ($account | ConvertTo-Json -Depth 6) }
    }

    # A pretend cloud: an account that writes in East US and also has West US.
    function New-FakeAzure {
        $global:FakeAzure = @{
            Calls = [System.Collections.Generic.List[string]]::new()
            Tags = @{ env = 'old'; owner = 'bob' }
            Regions = @('East US', 'West US'); State = 'Succeeded'; MultiWrite = $false
            Pending = $null; MovesAfter = 0; PostStatus = 202
            DieAfterPost = $false; NoOperationHeader = $false
        }
    }

    $script:Account = '/subscriptions/0000/resourceGroups/demo-group/providers/Microsoft.DocumentDB/databaseAccounts/demo'
}

AfterAll {
    # Take the stand-ins away again, so they cannot leak into the session.
    foreach ($name in 'Connect-AzAccount', 'Get-AzResourceGroup', 'Get-AzTag', 'Update-AzTag', 'Invoke-AzRestMethod', 'Step-FakeAzure') {
        Remove-Item "function:global:$name" -ErrorAction SilentlyContinue
    }
    Remove-Variable FakeAzure -Scope Global -ErrorAction SilentlyContinue
    $env:PSModulePath = $script:OldModulePath
}

Describe 'hello sample' {
    It 'stops at the gate, then finishes after an approval' {
        $ctx = New-TestContext
        $file = Join-Path $TestDrive 'hello.json'
        $params = @{ RunId = 'h1'; Value = 'on'; Path = $file; Context = $ctx }

        # Job 1: "prepare" runs, "apply" waits for approval.
        $job1 = Invoke-Sample 'hello/Hello.ps1' $params
        $job1.Summary.outcome | Should -Be 'waiting-for-approval'
        $job1.Summary.stage | Should -Be 'apply'
        (Get-Content $file -Raw | ConvertFrom-Json).prepared | Should -Be 'yes'

        Approve-AstroStage -Context $ctx -RunbookId 'hello' -RunId 'h1' -StageId 'apply' -By 'alice'

        # Job 2: the same run id carries on from the gate.
        $job2 = Invoke-Sample 'hello/Hello.ps1' $params
        $job2.Summary.outcome | Should -Be 'succeeded'
        $data = Get-Content $file -Raw | ConvertFrom-Json
        $data.setting | Should -Be 'on'
        $data.verified | Should -Be 'yes'
    }
}

Describe 'approve-stage sample' {
    It 'records the approval a waiting run needs, so the next job carries on' {
        $ctx = New-TestContext
        $file = Join-Path $TestDrive 'approve.json'
        $params = @{ RunId = 'a1'; Value = 'on'; Path = $file; Context = $ctx }

        # Job 1 of hello stops at its gate.
        (Invoke-Sample 'hello/Hello.ps1' $params).Summary.outcome | Should -Be 'waiting-for-approval'

        # The approver's runbook records the approval and says so in one JSON line.
        $approve = Invoke-Sample 'approve-stage/Approve-Stage.ps1' @{
            RunbookId = 'hello'; RunId = 'a1'; StageId = 'apply'; By = 'alice'; Evidence = 'CHG-1'; Context = $ctx
        }
        $approve.Error | Should -BeNullOrEmpty
        $line = $approve.Lines | Where-Object { $_.StartsWith('ASTROMECH_APPROVAL ') } | Select-Object -Last 1
        $result = $line.Substring('ASTROMECH_APPROVAL '.Length) | ConvertFrom-Json
        $result.approved_by | Should -Be 'alice'
        $result.created | Should -BeTrue

        # A second approval changes nothing: the first one stands.
        $again = Invoke-Sample 'approve-stage/Approve-Stage.ps1' @{
            RunbookId = 'hello'; RunId = 'a1'; StageId = 'apply'; By = 'bob'; Context = $ctx
        }
        ($again.Lines | Where-Object { $_ -like '*already approved by alice*' }) | Should -Not -BeNullOrEmpty

        # Job 2 of hello, same run id, carries on and finishes.
        (Invoke-Sample 'hello/Hello.ps1' $params).Summary.outcome | Should -Be 'succeeded'
    }
}

Describe 'script-stages sample' {
    It 'runs its script files, and pins them with the runbook' {
        $ctx = New-TestContext
        $file = Join-Path $TestDrive 'script.json'
        $params = @{ RunId = 's1'; Value = 'blue'; Path = $file; Context = $ctx }

        (Invoke-Sample 'script-stages/Script-Stages.ps1' $params).Summary.outcome | Should -Be 'waiting-for-approval'
        Approve-AstroStage -Context $ctx -RunbookId 'script-stages' -RunId 's1' -StageId 'apply' -By 'alice'
        $job2 = Invoke-Sample 'script-stages/Script-Stages.ps1' $params
        $job2.Summary.outcome | Should -Be 'succeeded'
        $job2.Lines | Should -Contain 'setting is blue'
        (Get-Content $file -Raw | ConvertFrom-Json).setting | Should -Be 'blue'
    }

    It 'refuses to carry on when a script changed while the run waited' {
        # Work on a copy of the scripts, so the real ones are left alone.
        $copy = Join-Path $TestDrive 'scripts'
        Copy-Item (Join-Path $script:Samples 'script-stages' 'scripts') $copy -Recurse
        $ctx = New-TestContext
        $params = @{ RunId = 's2'; Path = (Join-Path $TestDrive 'pin.json'); ScriptRoot = $copy; Context = $ctx }

        (Invoke-Sample 'script-stages/Script-Stages.ps1' $params).Summary.outcome | Should -Be 'waiting-for-approval'
        Add-Content (Join-Path $copy 'Set-Key.ps1') '# edited after the run began'
        $job2 = Invoke-Sample 'script-stages/Script-Stages.ps1' $params
        $job2.Summary.outcome | Should -Be 'runbook-changed'
        $job2.Error | Should -Not -BeNullOrEmpty
    }

    It 'says what to do when the scripts folder is missing' {
        $params = @{ RunId = 's3'; ScriptRoot = (Join-Path $TestDrive 'nowhere'); Context = (New-TestContext) }
        (Invoke-Sample 'script-stages/Script-Stages.ps1' $params).Error.Exception.Message | Should -BeLike '*Hybrid Worker*'
    }
}

Describe 'tag-resource-group sample' {
    It 'sets the tag after an approval and leaves other tags alone' {
        New-FakeAzure
        $ctx = New-TestContext
        $params = @{ RunId = 't1'; ResourceId = '/subscriptions/0000/resourceGroups/demo-group'; Value = 'prod'; Context = $ctx }

        (Invoke-Sample 'tag-resource-group/Tag-ResourceGroup.ps1' $params).Summary.outcome | Should -Be 'waiting-for-approval'
        $global:FakeAzure.Tags.env | Should -Be 'old'
        Approve-AstroStage -Context $ctx -RunbookId 'tag-group' -RunId 't1' -StageId 'tag' -By 'alice'
        (Invoke-Sample 'tag-resource-group/Tag-ResourceGroup.ps1' $params).Summary.outcome | Should -Be 'succeeded'
        $global:FakeAzure.Tags.env | Should -Be 'prod'
        $global:FakeAzure.Tags.owner | Should -Be 'bob'
    }
}

Describe 'cosmos-failover sample' {
    BeforeEach {
        New-FakeAzure
        $script:Ctx = New-TestContext
        # The context's clock is a fake one, so "waiting" takes no real time.
        # -WaitMinutes 1 gives the failover stage 6 minutes a job (12 looks).
        $script:Params = @{ RunId = 'c1'; ResourceId = $script:Account; Region = 'West US'; WaitMinutes = 1; Context = $script:Ctx }
        function Approve-Failover {
            Approve-AstroStage -Context $script:Ctx -RunbookId 'cosmos-failover' -RunId 'c1' -StageId 'failover' -By 'alice' -Evidence 'CHG-1'
        }
        function Get-PostCount { @($global:FakeAzure.Calls | Where-Object { $_ -eq 'POST failoverPriorityChange' }).Count }
        # The failover stage's ledger record, to see what was saved on it.
        function Get-FailoverRecord {
            InModuleScope Astromech.Automation -Parameters @{ ctx = $script:Ctx; id = $script:Account } {
                Get-AstroLedgerRecord $ctx 'cosmos-failover' 'c1' 'failover' $id
            }
        }
    }

    It 'changes nothing before the approval' {
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'waiting-for-approval'
        $job.Summary.stage | Should -Be 'failover'
        $global:FakeAzure.Calls | Should -Not -Contain 'POST failoverPriorityChange'
    }

    It 'starts the failover, waits for it and verifies it' {
        # The failover "finishes" a few looks after it starts.
        $global:FakeAzure.MovesAfter = 3
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'succeeded'
        # The target is first and the other region keeps its place behind it.
        $global:FakeAzure.Regions | Should -Be @('West US', 'East US')
        Get-PostCount | Should -Be 1
        # Astromech did the waiting, by asking the operation URL.
        $global:FakeAzure.Calls | Should -Contain 'GET operation'
        $job.Lines | Should -Contain 'verified: writes in westus and the account is Succeeded'
    }

    It 'keeps waiting in a later job, without starting the failover twice' {
        # More looks than one job's stage time allows.
        $global:FakeAzure.MovesAfter = 20
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        $job2 = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        # Not "failed", not "indeterminate": nothing is wrong, Azure is slow.
        $job2.Summary.outcome | Should -Be 'paused'
        $job2.Summary.exit_code | Should -Be 6
        $job2.Summary.stage | Should -Be 'failover'
        # The operation URL is on the ledger for the next job.
        (Get-FailoverRecord).lro_token | Should -BeLike 'astromech:arm-op:https://management.azure.com/*operationsStatus/op1*'

        # Job 3 only waits: the request is not sent again.
        $job3 = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job3.Summary.outcome | Should -Be 'succeeded'
        Get-PostCount | Should -Be 1
    }

    It 'picks the failover up after a job that died before Azure''s answer arrived' {
        # THE RESTART GAP. Azure accepts the failover, but the job is cut off
        # before it sees the answer: no "accepted", no operation URL saved.
        $global:FakeAzure.DieAfterPost = $true
        $global:FakeAzure.MovesAfter = 6
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        $job2 = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job2.Summary.outcome | Should -Be 'indeterminate'      # this job cannot know
        (Get-FailoverRecord).lro_token | Should -BeNullOrEmpty  # nothing was saved

        # The next job has no URL to ask, so it asks the Busy block. The
        # account is "Updating": Azure IS failing over. It waits, and finishes.
        $job3 = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job3.Summary.outcome | Should -Be 'succeeded'
        Get-PostCount | Should -Be 1                            # never sent twice
        $global:FakeAzure.Regions | Should -Be @('West US', 'East US')
        $global:FakeAzure.Calls | Should -Not -Contain 'GET operation'
    }

    It 'still waits when Azure accepts but gives no operation URL' {
        $global:FakeAzure.NoOperationHeader = $true
        $global:FakeAzure.MovesAfter = 5
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        (Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params).Summary.outcome | Should -Be 'succeeded'
        Get-PostCount | Should -Be 1
    }

    It 'starts nothing when the account already writes in the target region' {
        $global:FakeAzure.Regions = @('West US', 'East US')
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        (Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params).Summary.outcome | Should -Be 'succeeded'
        $global:FakeAzure.Calls | Should -Not -Contain 'POST failoverPriorityChange'
    }

    It 'fails the preflight, before the gate, with every problem listed' {
        $global:FakeAzure.MultiWrite = $true
        $global:FakeAzure.State = 'Updating'
        $script:Params.Region = 'North Europe'
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'failed'
        $job.Summary.stage | Should -Be 'preflight'
        $job.Summary.message | Should -BeLike '*several regions*'
        $job.Summary.message | Should -BeLike '*Updating*'
        $job.Summary.message | Should -BeLike '*no replica in northeurope*'
        $global:FakeAzure.Calls | Should -Not -Contain 'POST failoverPriorityChange'
    }

    It 'marks the stage failed when Azure refuses the failover' {
        $global:FakeAzure.PostStatus = 409
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'failed'
        ($job.Summary.stages | Where-Object id -EQ 'failover').state | Should -Be 'failed'
    }

    It 'tries again in the next job when Azure throttles the request' {
        $global:FakeAzure.PostStatus = 429
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        # Nothing was started, so the irreversible stage is safe to run again.
        $global:FakeAzure.PostStatus = 202
        (Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params).Summary.outcome | Should -Be 'succeeded'
    }

    It 'leaves a person to check when Azure gave no clear answer and is doing nothing' {
        $global:FakeAzure.PostStatus = 500
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        # The account is idle and unchanged. Was the request refused, or did
        # it never arrive? Nothing can tell, so even with Azure healthy again
        # the stage is not started a second time.
        $global:FakeAzure.PostStatus = 202
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'indeterminate'
        $job.Summary.message | Should -BeLike '*Azure is not working on it now*'
        Get-PostCount | Should -Be 1
    }
}
