# Ledger.ps1 - the logbook that lets a run resume without repeating itself.
#
# PowerShell 7 runbooks have no checkpoints, and a cloud job is stopped at
# three hours. So before a stage acts, it writes down what it is about to do.
# A later job with the same run id reads the ledger and knows, for each stage:
#
#   intended     written down, not started
#   in-progress  started - the outcome may not be known
#   completed    done - skip it
#   failed       definitely failed - stop
#
# The rule that matters most: an irreversible stage that is "in-progress" with
# no proof it finished is NEVER run again by itself. A person must look.
#
# One row per stage of a run, in the state table:
#   PartitionKey = encode("runbook_id|run_id")
#   RowKey       = encode("stage|resource_id")
# Column names match the Python CLI's ledger, so either tool reads the other's.
#
# Every write is guarded twice:
#   * the fencing token - a job that lost its lease is refused;
#   * a version number  - a write based on a stale read is refused.

function ConvertTo-AstroLedgerEntity {
    # A ledger record as a table row.
    param([hashtable]$Record)
    $key = Get-AstroLedgerKey $Record.runbook_id $Record.run_id $Record.stage $Record.resource_id
    $entity = @{
        PartitionKey        = ConvertTo-AstroKeySegment (Get-AstroRunKey $Record.runbook_id $Record.run_id)
        RowKey              = ConvertTo-AstroKeySegment "$($Record.stage)|$($Record.resource_id)"
        runbook_id          = $Record.runbook_id
        run_id              = $Record.run_id
        stage               = $Record.stage
        # The stage's declared policy travels with the row, so a record read
        # back later still knows it is irreversible.
        stage_reversibility = $Record.stage_reversibility
        stage_gated         = [bool]$Record.stage_gated
        resource_id         = $Record.resource_id
        intent              = $Record.intent
        fencing_token       = [int]$Record.fencing_token
        state               = $Record.state
        version             = [int]$Record.version
    }
    # Optional columns are stored only when set (Table storage has no nulls).
    foreach ($name in 'observed_pre_state', 'expected_post_condition', 'post_condition', 'artifact_digest',
        'lro_token', 'last_error', 'created_at', 'updated_at') {
        if ($null -ne $Record[$name]) { $entity[$name] = $Record[$name] }
    }
    [void]$key
    return $entity
}

function ConvertFrom-AstroLedgerEntity {
    # A table row back to a ledger record (missing columns become $null).
    param([hashtable]$Entity)
    $record = @{}
    foreach ($name in 'runbook_id', 'run_id', 'stage', 'stage_reversibility', 'stage_gated', 'resource_id', 'intent',
        'fencing_token', 'state', 'version', 'observed_pre_state', 'expected_post_condition', 'post_condition',
        'artifact_digest', 'lro_token', 'last_error', 'created_at', 'updated_at') {
        $record[$name] = $Entity[$name]
    }
    $record.key = Get-AstroLedgerKey $record.runbook_id $record.run_id $record.stage $record.resource_id
    return $record
}

function Get-AstroLedgerRecord {
    # The stored record for one stage of one run, or $null.
    param($Context, [string]$RunbookId, [string]$RunId, [string]$StageId, [string]$ResourceId)
    $row = Get-AstroEntity $Context $Context.StateTable `
        (ConvertTo-AstroKeySegment (Get-AstroRunKey $RunbookId $RunId)) (ConvertTo-AstroKeySegment "$StageId|$ResourceId")
    if ($null -eq $row) { return $null }
    return ConvertFrom-AstroLedgerEntity $row.Entity
}

function Test-AstroIrreversible {
    # True if a started operation of this kind must never be started again.
    param([string]$Reversibility)
    return $Reversibility -in 'irreversible', 'point-of-no-return'
}

function Add-AstroLedgerIntent {
    # Write down a stage as "intended" before it runs. The first writer wins;
    # a second insert is a replay and throws.
    param($Context, [hashtable]$Run, $Stage, [int]$Token, [string]$ObservedPreState, $ExpectedPostCondition)
    $now = Get-AstroNow $Context
    $record = @{
        runbook_id              = $Run.runbook_id
        run_id                  = $Run.run_id
        stage                   = $Stage.Id
        stage_reversibility     = $Stage.Reversibility
        stage_gated             = [bool]$Stage.Gated
        resource_id             = $Run.resource_id
        intent                  = "run stage $($Stage.Id)"
        fencing_token           = $Token
        state                   = 'intended'
        version                 = 0
        observed_pre_state      = $ObservedPreState
        expected_post_condition = $ExpectedPostCondition
        created_at              = $now
        updated_at              = $now
    }
    if (-not (Add-AstroEntity $Context $Context.StateTable (ConvertTo-AstroLedgerEntity $record))) {
        throw (New-AstroException 'Replay' "stage $($Stage.Id) of run $($Run.run_id) is already recorded")
    }
    $record.key = Get-AstroLedgerKey $record.runbook_id $record.run_id $record.stage $record.resource_id
    return $record
}

function Update-AstroLedger {
    # Move a ledger record through its life. One function for every change so
    # the two guards (fence, version) are applied the same way each time.
    #
    #   begin     intended    -> in-progress   (exact token)
    #   complete  in-progress -> completed     (exact token; checks the result)
    #   fail      in-progress -> failed        (exact token)
    #   token     in-progress, save the "it finished" marker (exact token)
    #   note      in-progress, save why it is stuck          (exact token)
    #   resume    in-progress, adopt under a newer lease     (token >= stored)
    #   rebind    intended,    adopt under a newer lease     (token >  stored)
    #   reopen    in-progress/failed -> intended             (token >= stored)
    #
    # Throws 'Fence' for a stale token, 'Replay' for a wrong state or a lost
    # version race, 'PostCondition' when complete sees the wrong result.
    param(
        $Context,
        [hashtable]$Record,
        [ValidateSet('begin', 'complete', 'fail', 'token', 'note', 'resume', 'rebind', 'reopen')][string]$Change,
        [int]$Token,
        [string]$Text    # the observed state, failure reason, marker or note
    )
    # Always work from what is stored now, not from the caller's older copy.
    $stored = Get-AstroLedgerRecord $Context $Record.runbook_id $Record.run_id $Record.stage $Record.resource_id
    if ($null -eq $stored) { $stored = $Record }
    $key = $stored.key
    $exact = $Change -in 'begin', 'complete', 'fail', 'token', 'note'

    # Guard 1: the fencing token.
    if ($exact -and $Token -ne $stored.fencing_token) {
        throw (New-AstroException 'Fence' "stale fencing token $Token for $key (held by $($stored.fencing_token))")
    }
    if (-not $exact -and $Token -lt $stored.fencing_token) {
        throw (New-AstroException 'Fence' "cannot $Change $key with stale token $Token < held $($stored.fencing_token)")
    }

    # The state each change may start from.
    $from = switch ($Change) {
        'begin' { , @('intended') }
        'rebind' { , @('intended') }
        'reopen' { , @('in-progress', 'failed') }
        default { , @('in-progress') }
    }
    if ($stored.state -notin $from) {
        if ($Change -in 'resume', 'rebind') { return $null }   # nothing to adopt
        throw (New-AstroException 'Replay' "cannot $Change ${key}: state is $($stored.state)")
    }
    if ($Change -eq 'rebind' -and $Token -eq $stored.fencing_token) { return $null }   # already ours

    $updated = @{} + $stored
    $updated.version = [int]$stored.version + 1
    $updated.updated_at = Get-AstroNow $Context
    switch ($Change) {
        'begin' { $updated.state = 'in-progress'; $updated.post_condition = $null; $updated.artifact_digest = $null }
        'complete' {
            # Check the result against what was promised when the intent was
            # written. A mismatch is not "completed".
            if ($null -ne $stored.expected_post_condition -and $Text -cne $stored.expected_post_condition) {
                throw (New-AstroException 'PostCondition' "${key}: observed '$Text' != expected '$($stored.expected_post_condition)'")
            }
            $updated.state = 'completed'; $updated.post_condition = $Text; $updated.artifact_digest = $null
            $updated.last_error = $null
        }
        'fail' { $updated.state = 'failed'; $updated.post_condition = $Text; $updated.artifact_digest = $null }
        'token' { $updated.lro_token = $Text }
        'note' { $updated.last_error = $Text }
        'resume' { $updated.fencing_token = $Token }
        'rebind' { $updated.fencing_token = $Token }
        'reopen' {
            # Back to "intended" so it can be tried again. The reason is kept
            # as the audit trail of why a person allowed that.
            $updated.state = 'intended'; $updated.fencing_token = $Token
            $updated.lro_token = $null; $updated.post_condition = $Text
        }
    }

    # Guard 2: the version. Re-read the row, check nobody moved it, then
    # replace it only if its ETag is still the one we just read.
    $entity = ConvertTo-AstroLedgerEntity $updated
    $row = Get-AstroEntity $Context $Context.StateTable $entity.PartitionKey $entity.RowKey
    $ok = $null -ne $row -and [int]$row.Entity.version -eq [int]$stored.version -and
        (Set-AstroEntity $Context $Context.StateTable $entity $row.ETag)
    if (-not $ok) {
        throw (New-AstroException 'Replay' "cannot $Change ${key}: another job changed it first")
    }
    return $updated
}
