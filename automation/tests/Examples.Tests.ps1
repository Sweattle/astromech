# Pester tests for the sample runbooks in examples/automation.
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
    $script:Samples = Join-Path $PSScriptRoot '..' '..' 'examples' 'automation'

    # The samples say "Import-Module Astromech.Automation", by name, as they
    # would in Azure. Put the repo's automation folder on the module path so
    # that name is found here too.
    $script:OldModulePath = $env:PSModulePath
    $env:PSModulePath = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path + [System.IO.Path]::PathSeparator + $env:PSModulePath

    # A fresh in-memory store with its tables and container made.
    function New-TestContext {
        $ctx = New-AstroContext -InMemory -AllowMutableAudit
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

    # Stand-in for Azure Resource Manager (Az.Accounts), for the Cosmos sample.
    #   GET   returns the pretend account. Each GET also counts down
    #         "MovesAfter": when it reaches zero a started failover "finishes".
    #   POST  starts a failover, or answers with the status in "PostStatus".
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
            return [pscustomobject]@{ StatusCode = 202; Content = '' }
        }
        if ($azure.Pending) {
            if ($azure.MovesAfter -le 0) {
                $azure.Regions = $azure.Pending; $azure.Pending = $null; $azure.State = 'Succeeded'
            } else { $azure.MovesAfter-- }
        }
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
        }
    }

    $script:Account = '/subscriptions/0000/resourceGroups/demo-group/providers/Microsoft.DocumentDB/databaseAccounts/demo'
}

AfterAll {
    # Take the stand-ins away again, so they cannot leak into the session.
    foreach ($name in 'Connect-AzAccount', 'Get-AzResourceGroup', 'Get-AzTag', 'Update-AzTag', 'Invoke-AzRestMethod') {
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
        # -PollSeconds 0: the wait stage looks without sleeping.
        $script:Params = @{ RunId = 'c1'; ResourceId = $script:Account; Region = 'West US'; PollSeconds = 0; WaitMinutes = 1; Context = $script:Ctx }
        function Approve-Failover {
            Approve-AstroStage -Context $script:Ctx -RunbookId 'cosmos-failover' -RunId 'c1' -StageId 'start-failover' -By 'alice' -Evidence 'CHG-1'
        }
    }

    It 'changes nothing before the approval' {
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'waiting-for-approval'
        $job.Summary.stage | Should -Be 'start-failover'
        $global:FakeAzure.Calls | Should -Not -Contain 'POST failoverPriorityChange'
    }

    It 'starts the failover, waits for it and verifies it' {
        # The failover "finishes" on the third look.
        $global:FakeAzure.MovesAfter = 2
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'succeeded'
        # The target is first and the other region keeps its place behind it.
        $global:FakeAzure.Regions | Should -Be @('West US', 'East US')
        @($global:FakeAzure.Calls | Where-Object { $_ -eq 'POST failoverPriorityChange' }).Count | Should -Be 1
        $job.Lines | Should -Contain 'verified: writes in westus and the account is Succeeded'
    }

    It 'keeps waiting in a later job, without starting the failover twice' {
        # More looks than one job's wait allows (1 minute = 60 looks).
        $global:FakeAzure.MovesAfter = 70
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        $job2 = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job2.Summary.outcome | Should -Not -Be 'succeeded'
        $job2.Summary.stage | Should -Be 'wait-failover'
        ($job2.Summary.stages | Where-Object id -EQ 'start-failover').state | Should -Be 'completed'

        # Job 3 only waits: "start-failover" is done and is not run again.
        $job3 = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job3.Summary.outcome | Should -Be 'succeeded'
        @($global:FakeAzure.Calls | Where-Object { $_ -eq 'POST failoverPriorityChange' }).Count | Should -Be 1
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
        ($job.Summary.stages | Where-Object id -EQ 'start-failover').state | Should -Be 'failed'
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

    It 'leaves a person to check when Azure gives no clear answer' {
        $global:FakeAzure.PostStatus = 500
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        Approve-Failover
        [void](Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params)
        # Even with Azure healthy again, the stage is not started a second time.
        $global:FakeAzure.PostStatus = 202
        $job = Invoke-Sample 'cosmos-failover/Cosmos-Failover.ps1' $script:Params
        $job.Summary.outcome | Should -Be 'indeterminate'
        $global:FakeAzure.Calls | Where-Object { $_ -eq 'POST failoverPriorityChange' } | Should -HaveCount 1
    }
}
