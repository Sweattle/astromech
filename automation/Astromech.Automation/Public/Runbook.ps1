# Runbook.ps1 - what a runbook author writes: stages, a runbook, and "run it".

function New-AstroStage {
    <#
    .SYNOPSIS
    Declare one stage of a runbook.

    .DESCRIPTION
    A stage is a step with a safety policy attached:

      -Gated          needs an approval before it may run.
      -ReadOnly       changes nothing (safe to run again).
      -Irreversible   cannot be undone. Once started it is never started
                      again by itself, even if the job dies half way.
      (neither)       reversible: safe to simply run again.

    And up to four script blocks:

      -Act      does the work. Required.
      -Observe  reports the current state as text.
      -Desired  the text Observe should report once the stage is done.
      -Busy     returns $true while the resource is in the middle of a
                change, $false once it has settled. It only reads.

    Give -Busy to a stage that starts a slow Azure change. If a job dies
    after the request was sent, the next job uses it to tell "Azure is still
    working on it" from "nothing is happening". For a Cosmos DB account that
    is: provisioningState is not 'Succeeded'.

    Give Observe and Desired whenever you can. With them, a stage that is
    already done is recognised and skipped without acting, and the result is
    checked after Act. Without them the stage runs at most once and its own
    success is the only evidence.

    Each script block is given one argument describing the run:
    RunbookId, RunId, ResourceId, StageId, Parameters, FencingToken, and
    EnsureLease() to re-check the lease inside a long Act.

    An error in Observe, Desired or Busy, thrown or only reported, means the
    question could not be answered. If "not found" is one of the answers, tell it
    from "could not ask": list and filter, or catch the error and look at it.
    -ErrorAction SilentlyContinue hides both alike.

    .PARAMETER MaxMinutes
    The longest this stage may take. The lease is stretched to cover it, and
    a job will not start the stage unless that much of its time budget is
    left. A cloud job is stopped at three hours, so one stage must fit well
    inside that: split a long wait into a "start" stage and a "check" stage.

    .EXAMPLE
    New-AstroStage -Id 'tag' -Gated -Irreversible `
        -Observe { (Get-AzTag -ResourceId $ResourceId).Properties.TagsProperty['env'] } `
        -Desired { $Value } `
        -Act     { Update-AzTag -ResourceId $ResourceId -Tag @{ env = $Value } -Operation Merge }
    #>
    [CmdletBinding(DefaultParameterSetName = 'Reversible')]
    param(
        [Parameter(Mandatory)][string]$Id,
        [Parameter(Mandatory)][scriptblock]$Act,
        [scriptblock]$Observe,
        $Desired,
        [scriptblock]$Busy,
        [switch]$Gated,
        [Parameter(ParameterSetName = 'ReadOnly')][switch]$ReadOnly,
        [Parameter(ParameterSetName = 'Irreversible')][switch]$Irreversible,
        [Parameter(ParameterSetName = 'Explicit')]
        [ValidateSet('reversible', 'read-only', 'soft-gate', 'irreversible', 'point-of-no-return')][string]$Reversibility,
        [ValidateRange(1, 170)][int]$MaxMinutes = 15
    )
    if (-not (Test-AstroId $Id)) { throw "stage id must be lowercase letters, digits and '-' (max 63): '$Id'" }
    if ($null -ne $Desired -and $Desired -isnot [scriptblock] -and $Desired -isnot [string]) {
        throw "stage '$Id': -Desired must be a script block or a string"
    }
    if ($null -ne $Desired -and $null -eq $Observe) {
        throw "stage '$Id': -Desired needs -Observe (there is nothing to compare the desired state with)"
    }
    $policy = if ($Reversibility) { $Reversibility } elseif ($ReadOnly) { 'read-only' } elseif ($Irreversible) { 'irreversible' } else { 'reversible' }
    return [pscustomobject]@{
        PSTypeName    = 'Astromech.Stage'
        Id            = $Id
        Reversibility = $policy
        Gated         = [bool]$Gated
        Observe       = $Observe
        Desired       = $Desired
        Act           = $Act
        Busy          = $Busy
        MaxMinutes    = $MaxMinutes
    }
}

function New-AstroRunbook {
    <#
    .SYNOPSIS
    Bundle stages, in order, into a runbook.

    .PARAMETER Name
    The runbook's id: lowercase letters, digits and '-'. It is part of every
    storage key, so do not rename a runbook that has runs in flight.

    .PARAMETER Version
    Your own version label ("1.4.0", a commit id). Optional; it is added to
    the fingerprint a run is pinned to.

    .PARAMETER Path
    The runbook's own file, hashed into the fingerprint. Defaults to the
    script that called this command, when that can be worked out.

    .PARAMETER Sources
    Extra files or folders a stage depends on (a script, a template), pinned
    along with the runbook.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][object[]]$Stages,
        [string]$Version,
        [string]$Path,
        [string[]]$Sources = @()
    )
    if (-not (Test-AstroId $Name)) { throw "runbook name must be lowercase letters, digits and '-' (max 63): '$Name'" }
    $seen = @{}
    foreach ($stage in $Stages) {
        if ($stage.PSObject.TypeNames -notcontains 'Astromech.Stage') { throw 'every stage must come from New-AstroStage' }
        if ($seen.ContainsKey($stage.Id)) { throw "runbook '$Name' declares stage '$($stage.Id)' twice" }
        $seen[$stage.Id] = $true
    }
    if ($PSBoundParameters.ContainsKey('Version') -and -not $Version.Trim()) { throw 'a runbook version label must not be blank' }
    # The file that called us is part of what the runbook is.
    if (-not $Path) { $Path = $MyInvocation.PSCommandPath }
    return [pscustomobject]@{
        PSTypeName = 'Astromech.Runbook'
        Id         = $Name
        Stages     = @($Stages)
        Label      = $(if ($Version) { $Version.Trim() } else { $null })
        Path       = $Path
        Sources    = @($Sources)
    }
}

function Stop-AstroStage {
    <#
    .SYNOPSIS
    End a stage's Act block early, telling Astromech what kind of failure it is.

    .DESCRIPTION
    By default, an error inside Act means "outcome unknown", whether it was
    thrown or only reported, as most cmdlets do: Astromech cannot tell whether
    the change happened, so an irreversible stage is then left for a person to
    check. An error you expect needs try/catch or -ErrorAction SilentlyContinue.
    What a program writes to stderr does not count, and nor does its exit code:
    check $LASTEXITCODE yourself. When your code DOES know, say so:

      Stop-AstroStage -NotStarted 'throttled, nothing was sent'
        Nothing was started. The stage goes back to "intended" and the next
        job simply tries again.

      Stop-AstroStage -Rejected 'the provider refused: name already taken'
        Definitely refused. The stage is marked failed and the run stops.

    Only use -NotStarted when you are sure. If in doubt, let the error throw.
    #>
    [CmdletBinding()]
    param(
        [Parameter(ParameterSetName = 'NotStarted', Mandatory)][string]$NotStarted,
        [Parameter(ParameterSetName = 'Rejected', Mandatory)][string]$Rejected
    )
    if ($PSCmdlet.ParameterSetName -eq 'NotStarted') { throw (New-AstroException 'NotStarted' $NotStarted) }
    throw (New-AstroException 'Rejected' $Rejected)
}

function Save-AstroOperation {
    <#
    .SYNOPSIS
    Inside Act: save the URL Azure gave for a request it has accepted.

    .DESCRIPTION
    A slow Azure change (a Cosmos DB failover, say) answers "202 Accepted"
    straight away and does the work in the background. The answer carries an
    Azure-AsyncOperation header (or Location, if there is no such header): a
    URL to ask how the work is going.

    Call this straight after Azure accepts, BEFORE waiting. The URL is written
    to the ledger at once, under the lease. If the job then dies, the ledger
    still shows that the request landed and where to ask about it, so the
    stage is not left as "nobody knows whether anything was sent".

    The URL is stored in the ledger only. It is not written to the job log or
    the audit trail, since Azure may put a signature in it.

    .EXAMPLE
    $response = Invoke-AzRestMethod -Method POST -Path $path -Payload $body
    if ($response.StatusCode -eq 202) {
        Save-AstroOperation -Url $response.Headers.GetValues('Azure-AsyncOperation')[0]
    }
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Url)

    # Only meaningful while a stage's Act block is running: that is the only
    # time there is an "in-progress" ledger record to save the URL on.
    $active = $script:AstroActive
    if ($null -eq $active) { throw 'Save-AstroOperation only works inside a stage''s Act block' }

    # Check the shape before anything is written. A blank or relative value
    # could never be asked about later, so refuse it now, while the runbook's
    # author can still see the mistake.
    $text = $Url.Trim()
    if ($text -notmatch '^https://\S+$') {
        throw 'Save-AstroOperation needs the https URL from the Azure-AsyncOperation or Location header'
    }

    # Still our lease? A job that lost it must not write. A failed read must not
    # throw away the only handle to work Azure has already accepted.
    Assert-AstroLeaseNotLost $active.S.Ctx $active.S.Keeper
    # Write it now, not when Act returns. The write is guarded by the fencing
    # token and re-reads the stored row first, like every ledger write.
    [void](Update-AstroLedger $active.S.Ctx $active.Record token $active.S.Token "$script:AstroArmOperation$text")
}

function Invoke-AstroRunbook {
    <#
    .SYNOPSIS
    Run (or resume) a runbook against one resource, safely.

    .DESCRIPTION
    Runs every stage it can, in order, and stops when the run finishes,
    fails, reaches a gate with no approval, runs low on time, or cannot
    safely continue. Start another job with the SAME -RunId to carry on:
    finished stages are skipped and nothing irreversible is done twice.

    Output: one line per stage as it goes, then a last line that starts with
    ASTROMECH_SUMMARY followed by JSON. A caller (such as an Azure DevOps
    pipeline) reads "outcome" from that line:

      succeeded             all stages done
      waiting-for-approval  stopped at a gate; approve, then start a new job
      paused                nothing is wrong, but this job must end (its time
                            is nearly spent, say); start a new job
      failed                a stage failed
      indeterminate         a person needs to look before anything more runs
      lease-lost            this job lost the lease part way and stopped
      busy                  another job holds the lease; nothing was done
      runbook-changed       the code is not what the run began with

    The job ends in error (so Automation shows it Failed) for failed,
    indeterminate, lease-lost and runbook-changed. Use -PassThru to get the
    result as an object instead, with no output lines and no error.

    .PARAMETER RunId
    Names this piece of work (a change number, the pipeline run id). Each
    Automation job has a new job id, so the run id must be one you choose and
    pass to every job of the same run.

    .PARAMETER ResourceId
    What the run acts on. The lease is held per resource.

    .PARAMETER Parameters
    Run parameters. Fixed for the life of the run id.

    .PARAMETER TimeBudgetMinutes
    How long this job may run before it stops cleanly between stages.
    Default 165 (2h45m), inside the three-hour limit on cloud jobs.

    .PARAMETER LeaseMinutes
    How long the lease lasts between renewals. Default 5.

    .PARAMETER NoHeartbeat
    Do not renew the lease in the background. The lease is still stretched
    to cover each stage's -MaxMinutes before the stage starts.

    .PARAMETER AllowSelfApproval
    Run even if this identity can write approvals. Before anything else, a
    run checks that its identity cannot write to the approvals table (it
    tries, with a throwaway row): if it could, it could approve its own
    gates, so the run refuses. Use this only for a trial. The check is
    skipped for the in-memory store and a local emulator, where there is
    only one identity.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Runbook,
        [Parameter(Mandatory)][string]$RunId,
        [Parameter(Mandatory)][string]$ResourceId,
        [hashtable]$Parameters = @{},
        [string]$StartedBy = 'automation',
        $Context,
        [ValidateRange(1, 100000)][int]$TimeBudgetMinutes = 165,
        [ValidateRange(1, 180)][int]$LeaseMinutes = 5,
        [switch]$NoHeartbeat,
        [switch]$AllowSelfApproval,
        [switch]$PassThru
    )
    if ($Runbook.PSObject.TypeNames -notcontains 'Astromech.Runbook') { throw '-Runbook must come from New-AstroRunbook' }
    if (-not $Context) {
        if (-not $env:ASTROMECH_STORAGE_ACCOUNT) {
            throw 'say where the state lives: pass -Context (New-AstroContext), or set ASTROMECH_STORAGE_ACCOUNT'
        }
        $Context = New-AstroContext -StorageAccount $env:ASTROMECH_STORAGE_ACCOUNT
    }
    foreach ($stage in $Runbook.Stages) {
        if ($stage.MaxMinutes -gt $TimeBudgetMinutes) {
            throw "stage '$($stage.Id)' may take $($stage.MaxMinutes) minutes, more than the job's $TimeBudgetMinutes minute budget; it could never start"
        }
    }

    # A run must not be able to approve its own gates.
    if (-not $Context.SingleIdentity -and (Test-AstroTableWritable $Context $Context.ApprovalsTable)) {
        $problem = "the identity running this ($(Get-AstroWorkloadIdentity $Context)) can write to the approvals table '$($Context.ApprovalsTable)', so a run could approve its own gates"
        if (-not $AllowSelfApproval) {
            throw "$problem. Give it Storage Table Data Reader on that one table and no Table role on the whole account, so only the approver identity can write approvals. For a trial, -AllowSelfApproval runs anyway."
        }
        Write-Warning "$problem. Running anyway (-AllowSelfApproval)."
    }

    # Parameters are stored as text, so make every value a string once, here.
    $parameterMap = [hashtable]::new([System.StringComparer]::Ordinal)
    foreach ($name in $Parameters.Keys) { $parameterMap[[string]$name] = [string]$Parameters[$name] }

    # Progress lines go to the job's Output stream as they happen.
    $cmdlet = $PSCmdlet
    $quiet = [bool]$PassThru
    $say = { param($text) if (-not $quiet) { $cmdlet.WriteObject([string]$text) } }.GetNewClosure()

    $version = Get-AstroRunbookVersion $Runbook
    $result = $null
    $run = Open-AstroRun $Context $Runbook.Id $RunId $ResourceId $parameterMap $StartedBy $version

    if ($run.state -eq 'succeeded') {
        # Finished on an earlier job: nothing to do, not even take the lease.
        $result = @{ Outcome = 'succeeded'; Stage = $null; Message = 'the run had already succeeded' }
    } else {
        $lease = $null
        try { $lease = Lock-AstroResource $Context $ResourceId ([timespan]::FromMinutes($LeaseMinutes)) }
        catch {
            if ((Get-AstroErrorKind $_) -ne 'LockConflict') { throw }
            $result = @{ Outcome = 'busy'; Stage = $null; Message = $_.Exception.Message }
        }
        if ($lease) {
            $keeper = New-AstroKeeper $lease ([timespan]::FromMinutes($LeaseMinutes))
            if (-not $NoHeartbeat) { Start-AstroHeartbeat $Context $keeper ($LeaseMinutes * 60 / 3) }
            try {
                $state = @{
                    Ctx = $Context; Runbook = $Runbook; Run = $run; Version = $version; Keeper = $keeper; Token = $lease.Token
                    Trail = $null; Say = $say; StartedAt = (Get-AstroNow $Context); BudgetMinutes = $TimeBudgetMinutes
                    OutputText = $null; Stage = $null; StageContext = $null
                }
                $result = Invoke-AstroRunLocked $state
            } finally {
                # Always stop the heartbeat and release the lease, even if
                # something unexpected was thrown.
                Stop-AstroKeeper $Context $keeper
            }
        }
    }

    $summary = Get-AstroRunSummary $Context $Runbook $RunId $ResourceId $result
    if ($PassThru) { return $summary }
    $PSCmdlet.WriteObject('ASTROMECH_SUMMARY ' + (ConvertTo-AstroJson $summary -Compact))
    if ($summary.outcome -in 'failed', 'indeterminate', 'lease-lost', 'runbook-changed') {
        # End the job in error on purpose, so Automation shows it as Failed.
        throw "Astromech run $RunId ended $($summary.outcome)$(if ($summary.stage) { " at stage $($summary.stage)" }): $($summary.message)"
    }
}

function Get-AstroRunSummary {
    # The end-of-job summary: outcome, where it stopped, and every stage's state.
    param($Context, $Runbook, [string]$RunId, [string]$ResourceId, [hashtable]$Result)
    $stages = [System.Collections.Generic.List[object]]::new()
    foreach ($stage in $Runbook.Stages) {
        $record = Get-AstroLedgerRecord $Context $Runbook.Id $RunId $stage.Id $ResourceId
        $stages.Add([ordered]@{ id = $stage.Id; state = $(if ($record) { $record.state } else { 'not-started' }); gated = [bool]$stage.Gated })
    }
    $run = Get-AstroRun $Context $Runbook.Id $RunId
    $head = $null
    try { $head = $Context.AuditHeads["$($Runbook.Id)|$RunId"].Hash } catch { }
    return [ordered]@{
        astromech       = 'summary'
        outcome         = $Result.Outcome
        exit_code       = $script:AstroExitCodes[$Result.Outcome]
        runbook_id      = $Runbook.Id
        run_id          = $RunId
        resource_id     = $ResourceId
        stage           = $Result.Stage
        message         = $Result.Message
        run_state       = $(if ($run) { $run.state } else { $null })
        runbook_version = $(if ($run) { $run.runbook_version } else { $null })
        # The hash of the last audit record. Keep it (the job log does): it
        # lets you prove later that nothing was cut off the end of the trail.
        audit_head      = $head
        stages          = $stages.ToArray()
    }
}
