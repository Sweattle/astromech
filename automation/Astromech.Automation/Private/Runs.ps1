# Runs.ps1 - the run record and the approvals.
#
# The run record is one row per run: which runbook, which resource, the
# parameters, who started it, the overall state, the stage it is on, the last
# error, and the fingerprint of the runbook code it began with (the "pin").
#   PartitionKey = encode("runbook_id|run_id")   RowKey = 'run'
# It shares the state table with the ledger and the lease.
# Every save replaces the whole row, so a column the Python CLI writes has to be
# in both lists below, even one this module doesn't use. Otherwise it is lost.
#
# Approvals live in a table of their OWN. That is the point of the design:
# the identity that runs runbooks is granted read access to that table and
# nothing more, so a run cannot approve its own gate. Only the approver's
# identity can write there.
#   PartitionKey = encode("runbook_id|run_id")   RowKey = encode(stage_id)
# Approvals are insert-only: the first approval for a stage stands.
#
# A "repin" (an approver accepting changed runbook code for one run) is kept
# in the same table under a key no stage id can take: "@repin:<from>:<to>".

$script:AstroRunRow = 'run'
$script:AstroRepinPrefix = '@repin:'

# --------------------------------------------------------------------------- #
# Run record
# --------------------------------------------------------------------------- #

function ConvertTo-AstroRunEntity {
    param([hashtable]$Run)
    $entity = @{
        PartitionKey  = ConvertTo-AstroKeySegment (Get-AstroRunKey $Run.runbook_id $Run.run_id)
        RowKey        = $script:AstroRunRow
        runbook_id    = $Run.runbook_id
        run_id        = $Run.run_id
        resource_id   = $Run.resource_id
        started_by    = $Run.started_by
        state         = $Run.state
        # Parameters are kept as one JSON string, written the way Python writes it.
        parameters    = ConvertTo-AstroJson $Run.parameters
        fencing_token = [int]$Run.fencing_token
        version       = [int]$Run.version
    }
    foreach ($name in 'current_stage', 'last_error', 'created_at', 'updated_at', 'runbook_version', 'runbook_label',
        'pause_asked_by', 'trip', 'environment') {
        if ($null -ne $Run[$name]) { $entity[$name] = $Run[$name] }
    }
    if ($Run.runbook_sources -and $Run.runbook_sources.Count -gt 0) {
        $entity.runbook_sources = ConvertTo-AstroJson $Run.runbook_sources
    }
    return $entity
}

function ConvertFrom-AstroRunEntity {
    param([hashtable]$Entity)
    $run = @{}
    foreach ($name in 'runbook_id', 'run_id', 'resource_id', 'started_by', 'state', 'fencing_token', 'version',
        'current_stage', 'last_error', 'created_at', 'updated_at', 'runbook_version', 'runbook_label',
        'pause_asked_by', 'trip', 'environment') {
        $run[$name] = $Entity[$name]
    }
    # Runs saved before the rename have them under "inputs".
    $saved = if ($Entity.ContainsKey('parameters')) { $Entity['parameters'] } else { $Entity['inputs'] }
    $run.parameters = ConvertFrom-AstroJson ([string]$saved)
    $run.runbook_sources = if ($Entity.runbook_sources) { ConvertFrom-AstroJson ([string]$Entity.runbook_sources) } else { @{} }
    $run.key = Get-AstroRunKey $run.runbook_id $run.run_id
    return $run
}

function Get-AstroRun {
    # The run record, or $null if the run was never started.
    param($Context, [string]$RunbookId, [string]$RunId)
    $row = Get-AstroEntity $Context $Context.StateTable (ConvertTo-AstroKeySegment (Get-AstroRunKey $RunbookId $RunId)) $script:AstroRunRow
    if ($null -eq $row) { return $null }
    return ConvertFrom-AstroRunEntity $row.Entity
}

function Test-AstroSameParameters {
    # True if two parameter maps hold the same names and values.
    param($A, $B)
    return (ConvertTo-AstroJson $A -Compact) -ceq (ConvertTo-AstroJson $B -Compact)
}

function Open-AstroRun {
    # Create the run record, or return the existing one for a re-run.
    # A run id names ONE piece of work. Re-using it for another resource or
    # other parameters would let the ledger treat new work as already done, so
    # that is refused.
    param($Context, [string]$RunbookId, [string]$RunId, [string]$ResourceId, [hashtable]$Parameters, [string]$StartedBy, $Version)
    $now = Get-AstroNow $Context
    $run = @{
        runbook_id      = $RunbookId
        run_id          = $RunId
        resource_id     = $ResourceId
        started_by      = $StartedBy
        state           = 'running'
        parameters      = $Parameters
        fencing_token   = 0
        version         = 0
        created_at      = $now
        updated_at      = $now
        runbook_version = $Version.Fingerprint
        runbook_label   = $Version.Label
        runbook_sources = $Version.Manifest
    }
    if (Add-AstroEntity $Context $Context.StateTable (ConvertTo-AstroRunEntity $run)) {
        $run.key = Get-AstroRunKey $RunbookId $RunId
        return $run
    }
    $existing = Get-AstroRun $Context $RunbookId $RunId
    if ($null -eq $existing) { throw (New-AstroException 'RunConflict' "run $RunbookId|$RunId contended") }
    if ($existing.resource_id -cne $ResourceId -or -not (Test-AstroSameParameters $existing.parameters $Parameters)) {
        throw (New-AstroException 'RunMismatch' ("run $RunbookId|$RunId already exists for resource " +
            "'$($existing.resource_id)' with different parameters; use a new run id"))
    }
    return $existing
}

function Set-AstroRun {
    # Fenced, version-checked update of the run record. $Changes is a
    # hashtable of fields to set. Retries a few times if it loses a race.
    # A job holding a lower fencing token than the last writer is refused, so
    # a job that lost its lease cannot overwrite the new holder's status.
    param($Context, [string]$RunbookId, [string]$RunId, [int]$Token, [hashtable]$Changes)
    $pk = ConvertTo-AstroKeySegment (Get-AstroRunKey $RunbookId $RunId)
    for ($attempt = 0; $attempt -lt 5; $attempt++) {
        $row = Get-AstroEntity $Context $Context.StateTable $pk $script:AstroRunRow
        if ($null -eq $row) { throw (New-AstroException 'UnknownRun' "no run $RunbookId|$RunId") }
        $stored = ConvertFrom-AstroRunEntity $row.Entity
        if ($Token -lt [int]$stored.fencing_token) {
            throw (New-AstroException 'Fence' "stale fencing token $Token for run $($stored.key) (written by $($stored.fencing_token))")
        }
        $updated = @{} + $stored
        foreach ($name in $Changes.Keys) { $updated[$name] = $Changes[$name] }
        $updated.version = [int]$stored.version + 1
        $updated.updated_at = Get-AstroNow $Context
        $updated.fencing_token = $Token
        if (Set-AstroEntity $Context $Context.StateTable (ConvertTo-AstroRunEntity $updated) $row.ETag) { return $updated }
    }
    throw (New-AstroException 'RunConflict' "run $RunbookId|${RunId}: too many concurrent updates")
}

# --------------------------------------------------------------------------- #
# Approvals
# --------------------------------------------------------------------------- #

function Get-AstroApprovalRows {
    # Every row for the run in the approvals table (approvals and repins).
    param($Context, [string]$RunbookId, [string]$RunId)
    $rows = Get-AstroPartition $Context $Context.ApprovalsTable (ConvertTo-AstroKeySegment (Get-AstroRunKey $RunbookId $RunId))
    $out = foreach ($row in $rows) {
        @{
            stage_id    = [string]$row.stage_id
            approved_by = [string]$row.approved_by
            reference   = [string]$row.reference
            approved_at = $row.approved_at
        }
    }
    return , @($out)
}

function Get-AstroApprovals {
    # The run's stage approvals, as a map of stage id -> approval.
    param($Context, [string]$RunbookId, [string]$RunId)
    $map = @{}
    foreach ($row in (Get-AstroApprovalRows $Context $RunbookId $RunId)) {
        if (-not $row.stage_id.StartsWith('@')) { $map[$row.stage_id] = $row }
    }
    return $map
}

function Get-AstroRepins {
    # Every accepted code change for the run, oldest first.
    param($Context, [string]$RunbookId, [string]$RunId)
    $out = foreach ($row in (Get-AstroApprovalRows $Context $RunbookId $RunId)) {
        if (-not $row.stage_id.StartsWith($script:AstroRepinPrefix)) { continue }
        $from, $to = $row.stage_id.Substring($script:AstroRepinPrefix.Length).Split(':', 2)
        @{
            from_version = $from
            to_version   = $to
            approved_by  = $row.approved_by
            reason       = $row.reference
            approved_at  = $row.approved_at
            key          = "repin|$($from.Substring(0, [Math]::Min(12, $from.Length)))|$($to.Substring(0, [Math]::Min(12, $to.Length)))"
        }
    }
    return , @($out | Sort-Object { '{0:o} {1}' -f $_.approved_at, $_.key })
}

function Add-AstroApprovalRow {
    # Insert one approval row. Returns $false if that stage of that run
    # already has one (the first approval stands).
    param($Context, [string]$RunbookId, [string]$RunId, [string]$StageId, [string]$ApprovedBy, [string]$Reference)
    $entity = @{
        PartitionKey = ConvertTo-AstroKeySegment (Get-AstroRunKey $RunbookId $RunId)
        RowKey       = ConvertTo-AstroKeySegment $StageId
        stage_id     = $StageId
        approved_by  = $ApprovedBy
        reference    = $Reference
        approved_at  = Get-AstroNow $Context
    }
    return Add-AstroEntity $Context $Context.ApprovalsTable $entity
}
