# Operate.ps1 - commands for the approver and the operator: approve a gate,
# accept a code change, reopen a stuck stage, show status, check the audit.

function Get-AstroRunbookParts {
    # Accept either a runbook object or just its id. Returns @{ Id; Runbook }.
    param($Runbook, [string]$RunbookId)
    if ($Runbook) {
        if ($Runbook.PSObject.TypeNames -notcontains 'Astromech.Runbook') { throw '-Runbook must come from New-AstroRunbook' }
        return @{ Id = $Runbook.Id; Runbook = $Runbook }
    }
    if (-not (Test-AstroId $RunbookId)) { throw "give -Runbook or a valid -RunbookId (got '$RunbookId')" }
    return @{ Id = $RunbookId; Runbook = $null }
}

function Approve-AstroStage {
    <#
    .SYNOPSIS
    Record that a person approved one gated stage of one run.

    .DESCRIPTION
    This is what the calling Azure DevOps pipeline runs after its environment
    approval, under the APPROVER identity (not the runbook's identity):

      1. the pipeline starts the Automation job; it stops at the gate
      2. the pipeline waits on an ADO environment approval
      3. the pipeline calls Approve-AstroStage with the approver's name and a
         link to the ADO approval as evidence
      4. the pipeline starts the next job with the same run id

    Why a separate identity: approvals live in their own table. The runbook's
    identity can only read it, so a run can never approve its own gate.

    Approvals are insert-only. The first approval for a stage stands;
    approving again returns the one already there and changes nothing.

    Astromech does not decide WHO may approve: the caller says who did and
    points at its own evidence. Astromech guarantees the approval is recorded
    once, never changed, and audited.

    .PARAMETER Evidence
    Where the approval came from: the ADO approval URL, a ticket id.

    .PARAMETER RequireDistinctApprover
    Four eyes: refuse if the only approver is the person who started the run.
    -By may name several people separated by commas; one who is not the
    starter is enough. Names are compared ignoring case, so -By and the run's
    -StartedBy must be in the same form (both logins, or both emails).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Context,
        $Runbook,
        [string]$RunbookId,
        [Parameter(Mandatory)][string]$RunId,
        [Parameter(Mandatory)][string]$StageId,
        [Parameter(Mandatory)][string]$By,
        [string]$Evidence = '',
        [switch]$RequireDistinctApprover
    )
    $parts = Get-AstroRunbookParts $Runbook $RunbookId
    if (-not $By.Trim()) { throw 'an approval must name who approved it' }
    if (-not (Test-AstroId $StageId)) { throw "not a stage id: '$StageId'" }
    $stage = $null
    if ($parts.Runbook) {
        # With the runbook in hand, check the stage exists and is gated.
        $stage = $parts.Runbook.Stages | Where-Object { $_.Id -ceq $StageId } | Select-Object -First 1
        if (-not $stage) { throw "runbook '$($parts.Id)' has no stage '$StageId'" }
        if (-not $stage.Gated) { throw "stage '$StageId' of runbook '$($parts.Id)' is not gated" }
    }
    if ($RequireDistinctApprover) {
        $run = Get-AstroRun $Context $parts.Id $RunId
        $starter = if ($run) { ([string]$run.started_by).Trim() } else { '' }
        if (-not $starter) { throw '-RequireDistinctApprover: the run does not say who started it, so the approver cannot be checked against them' }
        $approvers = @($By.Split(',') | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        if (-not @($approvers | Where-Object { $_ -ne $starter })) {
            throw "-RequireDistinctApprover: $($By.Trim()) started this run and cannot also approve it; someone else must"
        }
    }

    $created = Add-AstroApprovalRow $Context $parts.Id $RunId $StageId $By.Trim() $Evidence
    $approval = (Get-AstroApprovals $Context $parts.Id $RunId)[$StageId]
    if (-not $approval) { throw "approval for '$StageId' of run '$RunId' could not be read back" }

    # Try to write the audit record now. The approver's identity may have no
    # rights on the state table or the audit store; that is fine - the next
    # job of the run writes the record then, marked as recorded late.
    $audited = $false
    if ($created) {
        try {
            $run = Get-AstroRun $Context $parts.Id $RunId
            if ($run) {
                $auditStage = if ($stage) { $stage } else { [pscustomobject]@{ Id = $StageId; Reversibility = $null; Gated = $true } }
                Write-AstroAudit $Context $run ([int]$run.fencing_token) $auditStage 'approval-recorded' @{ Approval = $approval }
                $audited = $true
            }
        } catch {
            Write-Verbose "approval saved; its audit record will be written by the next job ($(Get-AstroErrorText $_))"
        }
    }
    return [pscustomobject]@{
        RunbookId  = $parts.Id
        RunId      = $RunId
        StageId    = $StageId
        ApprovedBy = $approval.approved_by
        Evidence   = $approval.reference
        ApprovedAt = $approval.approved_at
        Created    = [bool]$created      # $false: an earlier approval already stood
        Audited    = $audited
    }
}

function Approve-AstroRepin {
    <#
    .SYNOPSIS
    Accept that one run may continue on changed runbook code.

    .DESCRIPTION
    A run is pinned to the fingerprint of its runbook. If the code changes,
    the next job stops with "runbook-changed" and does nothing. An approver
    (again, not the runbook's own identity) can accept exactly that change,
    from the pinned fingerprint to the current one, for that one run. The
    next job then moves the pin and carries on.

    Needs read access to the run record, to find the fingerprint the run is
    pinned to.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Context,
        [Parameter(Mandatory)]$Runbook,
        [Parameter(Mandatory)][string]$RunId,
        [Parameter(Mandatory)][string]$By,
        [Parameter(Mandatory)][string]$Reason
    )
    $parts = Get-AstroRunbookParts $Runbook $null
    if (-not $By.Trim()) { throw 'a repin must name who accepted the change' }
    if (-not $Reason.Trim()) { throw 'a repin must say why the change is accepted' }
    $run = Get-AstroRun $Context $parts.Id $RunId
    if (-not $run) { throw "no run $($parts.Id)|$RunId" }
    $from = [string]$run.runbook_version
    $to = (Get-AstroRunbookVersion $Runbook).Fingerprint
    if (-not $from) { throw 'the run has no pin yet; nothing to accept' }
    if ($from -ceq $to) { throw 'the runbook has not changed since the run began; nothing to accept' }

    $created = Add-AstroApprovalRow $Context $parts.Id $RunId "$script:AstroRepinPrefix${from}:$to" $By.Trim() $Reason.Trim()
    $repins = Get-AstroRepins $Context $parts.Id $RunId
    $repin = $repins | Where-Object { $_.from_version -ceq $from -and $_.to_version -ceq $to } | Select-Object -First 1
    if ($created) {
        try {
            Write-AstroAudit $Context $run ([int]$run.fencing_token) $null 'runbook-repin-recorded' @{
                Approval = @{ approved_by = $repin.approved_by; reference = $repin.reason }
                Before = $from; After = $to; LedgerRef = "$($run.key)|$($repin.key)"
            }
        } catch { Write-Verbose "repin saved; its audit record will be written by the next job ($(Get-AstroErrorText $_))" }
    }
    return [pscustomobject]@{
        RunbookId = $parts.Id; RunId = $RunId; FromVersion = $from; ToVersion = $to
        ApprovedBy = $repin.approved_by; Reason = $repin.reason; Created = [bool]$created
    }
}

function Reset-AstroStage {
    <#
    .SYNOPSIS
    Put a stuck stage back to "intended" so the next job tries it again.

    .DESCRIPTION
    For the two states a re-run cannot clear by itself: a stage that FAILED,
    and a stage left IN-PROGRESS with its outcome unknown. A completed stage
    is refused: redoing finished work is exactly what the ledger prevents.

    For an irreversible stage you must add -ConfirmIrreversible. By doing so
    you are saying: "I checked the resource; the step did not happen (or it
    is safe to do again)". Astromech cannot check that for you. The reason
    you give is written to the audit trail.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Context,
        $Runbook,
        [string]$RunbookId,
        [Parameter(Mandatory)][string]$RunId,
        [Parameter(Mandatory)][string]$StageId,
        [Parameter(Mandatory)][string]$By,
        [Parameter(Mandatory)][string]$Reason,
        [switch]$ConfirmIrreversible
    )
    $parts = Get-AstroRunbookParts $Runbook $RunbookId
    if (-not $Reason.Trim()) { throw 'say why the stage is being reopened' }
    $run = Get-AstroRun $Context $parts.Id $RunId
    if (-not $run) { throw "no run $($parts.Id)|$RunId" }
    $record = Get-AstroLedgerRecord $Context $parts.Id $RunId $StageId $run.resource_id
    if (-not $record) { throw "stage '$StageId' of run '$RunId' has not been started; nothing to reopen" }
    if ($record.state -notin 'in-progress', 'failed') {
        throw "stage '$StageId' is $($record.state); only a failed or in-progress stage can be reopened"
    }
    if ((Test-AstroIrreversible $record.stage_reversibility) -and -not $ConfirmIrreversible) {
        throw ("stage '$StageId' is irreversible. Check the resource first. If the step did not happen, or it is safe " +
            'to do again, run this again with -ConfirmIrreversible')
    }

    # Reopening is a write to the run, so it takes the lease like a job does.
    # If a job is running right now, this is refused ("busy").
    $lease = Lock-AstroResource $Context $run.resource_id ([timespan]::FromMinutes(2))
    $keeper = New-AstroKeeper $lease ([timespan]::FromMinutes(2))
    try {
        $text = "reopened by ${By}: $($Reason.Trim())"
        $reopened = Update-AstroLedger $Context $record reopen $lease.Token $text
        $run = Set-AstroRun $Context $parts.Id $RunId $lease.Token @{ state = 'running'; last_error = $null }
        $stage = [pscustomobject]@{ Id = $StageId; Reversibility = $record.stage_reversibility; Gated = [bool]$record.stage_gated }
        $run.started_by = $By   # the audit record names the person who reopened it
        Write-AstroAudit $Context $run $lease.Token $stage 'stage-reopened' @{ Record = $reopened; Before = $record.state; After = $text }
    } finally {
        Stop-AstroKeeper $Context $keeper
    }
    return [pscustomobject]@{ RunbookId = $parts.Id; RunId = $RunId; StageId = $StageId; State = 'intended'; Reason = $text }
}

function Get-AstroRunStatus {
    <#
    .SYNOPSIS
    Show how a run is doing, across all its jobs.

    .DESCRIPTION
    Automation shows status per job. A run spans several jobs, so this reads
    the run record, the ledger and the approvals and shows the whole run:
    each stage's state, who approved it, why it is stuck, and whether a job
    holds the lease right now. With -Runbook, stages are listed in declared
    order, including ones not started yet.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]$Context,
        $Runbook,
        [string]$RunbookId,
        [Parameter(Mandatory)][string]$RunId
    )
    $parts = Get-AstroRunbookParts $Runbook $RunbookId
    $run = Get-AstroRun $Context $parts.Id $RunId
    if (-not $run) { return $null }
    $approvals = Get-AstroApprovals $Context $parts.Id $RunId

    # Every ledger row of the run sits in one partition, next to the run row.
    $records = @{}
    foreach ($row in (Get-AstroPartition $Context $Context.StateTable (ConvertTo-AstroKeySegment $run.key))) {
        if ($row.RowKey -eq 'run') { continue }
        $record = ConvertFrom-AstroLedgerEntity $row
        $records[$record.stage] = $record
    }
    $order = if ($parts.Runbook) { @($parts.Runbook.Stages | ForEach-Object { $_.Id }) } else { @($records.Keys | Sort-Object { $records[$_].created_at }) }
    $stages = foreach ($id in $order) {
        $record = $records[$id]
        $declared = if ($parts.Runbook) { $parts.Runbook.Stages | Where-Object { $_.Id -ceq $id } | Select-Object -First 1 } else { $null }
        $approval = $approvals[$id]
        [pscustomobject]@{
            StageId       = $id
            State         = $(if ($record) { $record.state } else { 'not-started' })
            Reversibility = $(if ($record) { $record.stage_reversibility } elseif ($declared) { $declared.Reversibility } else { $null })
            Gated         = $(if ($record) { [bool]$record.stage_gated } elseif ($declared) { [bool]$declared.Gated } else { $null })
            ApprovedBy    = $(if ($approval) { $approval.approved_by } else { $null })
            Result        = $(if ($record) { $record.post_condition } else { $null })
            LastError     = $(if ($record) { $record.last_error } else { $null })
            UpdatedAt     = $(if ($record) { $record.updated_at } else { $null })
        }
    }
    $lock = Read-AstroLock $Context $run.resource_id
    $busy = $null -ne $lock -and $lock.ExpiresAt -gt (Get-AstroNow $Context)
    return [pscustomobject]@{
        RunbookId      = $run.runbook_id
        RunId          = $run.run_id
        ResourceId     = $run.resource_id
        State          = $run.state
        CurrentStage   = $run.current_stage
        LastError      = $run.last_error
        StartedBy      = $run.started_by
        Parameters     = $run.parameters
        RunbookVersion = $run.runbook_version
        RunbookLabel   = $run.runbook_label
        CreatedAt      = $run.created_at
        UpdatedAt      = $run.updated_at
        # True while a job holds the lease on the resource.
        Busy           = $busy
        LeaseExpiresAt = $(if ($busy) { $lock.ExpiresAt } else { $null })
        Stages         = @($stages)
    }
}

function Get-AstroAudit {
    <#
    .SYNOPSIS
    Read one run's audit trail, oldest first.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)]$Context, $Runbook, [string]$RunbookId, [Parameter(Mandatory)][string]$RunId)
    $parts = Get-AstroRunbookParts $Runbook $RunbookId
    foreach ($row in (Read-AstroAuditTrail $Context $parts.Id $RunId).Rows) {
        $p = $row.Payload
        [pscustomobject]@{
            Sequence   = $row.Sequence
            EmittedAt  = $p['emitted_at']
            Action     = $p['action']
            Stage      = $p['stage']
            By         = $p['human_identity']
            Identity   = $p['workload_identity']
            Evidence   = $p['approval_ref']
            Before     = $p['before_state']
            After      = $p['after_state']
            LedgerRef  = $p['ledger_ref']
            Hash       = $row.Hash
        }
    }
}

function Test-AstroAudit {
    <#
    .SYNOPSIS
    Check that one run's audit trail has not been changed.

    .DESCRIPTION
    Recomputes every record's hash and checks each record links to the one
    before it. Returns a report: .Ok is $true when the chain is intact;
    .Problems says what is wrong and at which record.

    Compare .HeadHash with the "audit_head" a job printed in its summary
    line to show nothing was cut off the end.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)]$Context, $Runbook, [string]$RunbookId, [Parameter(Mandatory)][string]$RunId)
    $parts = Get-AstroRunbookParts $Runbook $RunbookId
    return Test-AstroAuditChain (Read-AstroAuditTrail $Context $parts.Id $RunId).Rows $parts.Id $RunId
}
