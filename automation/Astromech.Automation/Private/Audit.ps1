# Audit.ps1 - the hash-chained, write-once audit trail.
#
# Automation keeps job logs for 30 days and gives no proof they were not
# edited. This trail fixes both.
#
# Each record is one JSON line. It carries the hash of the record before it
# ("prev_hash") and its own hash ("hash"), where
#     hash = SHA-256( prev_hash + "\n" + canonical JSON of the record )
# So changing, removing or reordering any record breaks every hash after it,
# and Test-AstroAudit shows exactly where.
#
# Where it is kept (pick with New-AstroContext -AuditStore):
#   Blob  (default) one append blob per run, "<runbook_id>/<run_id>.jsonl", in
#         a container with an immutability policy. Azure itself then refuses
#         any change or delete. This is the true write-once store.
#   Table one row per record in a table of its own. Edits are *visible* (the
#         chain breaks) but Azure does not *refuse* them.
#
# The record fields, the canonical JSON and the hash are the same as the
# Python CLI's, so `astromech audit` can verify a trail written here.

$script:AstroGenesisHash = '0' * 64
$script:AstroLate = '[recorded late: the first audit write failed]'

function Get-AstroChainHash {
    # The hash of one record, linked to the record before it.
    param([hashtable]$Payload, [string]$PrevHash)
    return Get-AstroSha256 ($PrevHash + "`n" + (ConvertTo-AstroJson $Payload -Compact -Unicode))
}

function ConvertFrom-AstroAuditLines {
    # Parse the JSON lines of a trail into rows: @{ Payload; PrevHash; Hash; Sequence }.
    # A line that is not a JSON object is kept as an unreadable row, so the
    # check reports it instead of the read failing.
    param([string]$Text)
    $rows = [System.Collections.Generic.List[object]]::new()
    $number = 0
    foreach ($line in $Text.Split("`n")) {
        $number++
        $line = $line.Trim()
        if (-not $line) { continue }
        $raw = ConvertFrom-AstroJson $line -Quiet
        if ($raw -isnot [hashtable]) {
            $rows.Add(@{ Payload = @{ unreadable_line = $number }; PrevHash = ''; Hash = ''; Sequence = 0 })
            continue
        }
        $prev = [string]$raw['prev_hash']; $hash = [string]$raw['hash']
        $raw.Remove('prev_hash'); $raw.Remove('hash')
        $sequence = if ($raw['sequence'] -is [long]) { [int]$raw['sequence'] } else { 0 }
        $rows.Add(@{ Payload = $raw; PrevHash = $prev; Hash = $hash; Sequence = $sequence })
    }
    return , @($rows | Sort-Object { $_.Sequence })
}

function Read-AstroAuditTrail {
    # One run's stored audit rows, oldest first. Also returns the blob length
    # (the position the next append must name).
    param($Context, [string]$RunbookId, [string]$RunId, [switch]$CreateIfMissing)
    if ($Context.AuditStore -eq 'Table') {
        $rows = foreach ($row in (Get-AstroPartition $Context $Context.AuditTable (ConvertTo-AstroKeySegment (Get-AstroRunKey $RunbookId $RunId)))) {
            $payload = ConvertFrom-AstroJson ([string]$row.payload) -Quiet
            if ($payload -isnot [hashtable]) { $payload = @{ sequence = [long]$row.sequence; unreadable = $true } }
            @{ Payload = $payload; PrevHash = [string]$row.prev_hash; Hash = [string]$row.hash; Sequence = [int]$payload['sequence'] }
        }
        return @{ Rows = @($rows | Sort-Object { $_.Sequence }); Position = 0 }
    }
    $name = Get-AstroAuditBlobName $RunbookId $RunId
    $data = Read-AstroBlob $Context $name
    if ($null -eq $data -and $CreateIfMissing) {
        New-AstroAppendBlob $Context $name
        $data = Read-AstroBlob $Context $name
    }
    if ($null -eq $data) { $data = [byte[]]::new(0) }
    return @{ Rows = (ConvertFrom-AstroAuditLines ([System.Text.Encoding]::UTF8.GetString($data))); Position = $data.Length }
}

function Assert-AstroAuditReady {
    # Refuse to write an audit trail that could later be edited or deleted,
    # unless the caller said this is an emulator or a trial.
    param($Context)
    if ($Context.AuditChecked -or $Context.AuditStore -ne 'Blob' -or $Context.AllowMutableAudit) {
        $Context.AuditChecked = $true
        return
    }
    if (-not (Test-AstroContainerImmutable $Context)) {
        throw (New-AstroException 'AuditNotImmutable' ("audit container '$($Context.AuditContainer)' has no immutability policy, " +
            'so its records could be changed or deleted. Add a time-based retention policy with protected append ' +
            'writes. For an emulator or a trial only, use New-AstroContext -AllowMutableAudit'))
    }
    $Context.AuditChecked = $true
}

function Add-AstroAuditRecord {
    # Append one record to a run's trail and return its sequence number.
    # $Record holds every field except "sequence", which is the next number
    # after the trail's last record. If another writer appends first, re-read
    # the end of the trail and try again (a few times at most).
    param($Context, [hashtable]$Record)
    Assert-AstroAuditReady $Context
    $cacheKey = "$($Record.runbook_id)|$($Record.run_id)"
    for ($attempt = 0; $attempt -lt 5; $attempt++) {
        # The "head" is the end of the trail: last sequence, its hash, and the
        # blob length. It is cached per run so each append is one request.
        $head = $Context.AuditHeads[$cacheKey]
        if ($null -eq $head) {
            $trail = Read-AstroAuditTrail $Context $Record.runbook_id $Record.run_id -CreateIfMissing
            $head = @{ Sequence = 0; Hash = $script:AstroGenesisHash; Position = $trail.Position }
            if ($trail.Rows.Count -gt 0) {
                $last = $trail.Rows[-1]
                $head.Sequence = $last.Sequence
                if ($last.Hash) { $head.Hash = $last.Hash }
            }
        }
        $sequence = $head.Sequence + 1
        $payload = @{} + $Record
        $payload.sequence = $sequence
        $hash = Get-AstroChainHash $payload $head.Hash

        if ($Context.AuditStore -eq 'Table') {
            if ($Context.Kind -eq 'Memory' -and $Context.Memory.FailAudit) { throw (New-AstroException 'Storage' 'audit store unavailable (test)') }
            $entity = @{
                PartitionKey = ConvertTo-AstroKeySegment (Get-AstroRunKey $Record.runbook_id $Record.run_id)
                RowKey       = $sequence.ToString('D10')   # zero-padded so rows sort in order
                sequence     = $sequence
                action       = $Record.action
                # A real date column for browsing (the payload keeps the text form).
                emitted_at   = [System.DateTimeOffset]::Parse([string]$Record.emitted_at, [cultureinfo]::InvariantCulture).UtcDateTime
                payload     = ConvertTo-AstroJson $payload -Compact -Unicode
                prev_hash    = $head.Hash
                hash         = $hash
            }
            if ($null -ne $Record.stage) { $entity.stage = $Record.stage }
            $written = Add-AstroEntity $Context $Context.AuditTable $entity
            $position = 0
        } else {
            # The stored line: the record plus its two hashes, sorted keys.
            $row = @{} + $payload
            $row.prev_hash = $head.Hash
            $row.hash = $hash
            $data = [System.Text.Encoding]::UTF8.GetBytes((ConvertTo-AstroJson $row) + "`n")
            $written = Add-AstroBlobBlock $Context (Get-AstroAuditBlobName $Record.runbook_id $Record.run_id) $data $head.Position
            $position = $head.Position + $data.Length
        }
        if ($written) {
            $Context.AuditHeads[$cacheKey] = @{ Sequence = $sequence; Hash = $hash; Position = $position }
            return $sequence
        }
        $Context.AuditHeads.Remove($cacheKey)   # someone else appended: re-read
    }
    throw (New-AstroException 'AuditWrite' ("could not append to the audit trail of $cacheKey after 5 attempts " +
        '(other writers kept appending first)'))
}

function Test-AstroAuditChain {
    # Check one run's trail. Returns a report; .Ok is true when every hash
    # recomputes, every record links to the one before, sequences start at 1
    # with no gaps, and every record belongs to this run.
    #
    # What it cannot see: records cut off the END of the trail, or a whole
    # trail rewritten by someone who recomputes every hash. The immutable
    # blob container is what stops those; also compare HeadHash with the copy
    # printed in the job's summary line.
    param([object[]]$Rows, [string]$RunbookId, [string]$RunId)
    $problems = [System.Collections.Generic.List[string]]::new()
    $ordered = @($Rows | Sort-Object { $_.Sequence })
    if ($ordered.Count -eq 0) {
        return [pscustomobject]@{ Ok = $true; Count = 0; FirstSequence = $null; LastSequence = $null; HeadHash = $null; Gaps = @(); Problems = @() }
    }
    $seen = @{}
    foreach ($row in $ordered) {
        if ($seen.ContainsKey($row.Sequence)) { $problems.Add("sequence $($row.Sequence) appears more than once") }
        $seen[$row.Sequence] = $true
    }
    if ($ordered[0].Sequence -ne 1) {
        $problems.Add("the trail starts at $($ordered[0].Sequence), not 1: earlier records are missing")
    }
    $previous = $null
    foreach ($row in $ordered) {
        $seq = $row.Sequence
        $p = $row.Payload
        if ($p.ContainsKey('unreadable_line') -or $p.ContainsKey('unreadable')) {
            $problems.Add("record $seq cannot be read")
        } elseif ([string]$p['runbook_id'] -cne $RunbookId -or [string]$p['run_id'] -cne $RunId) {
            $problems.Add("record $seq belongs to $($p['runbook_id'])/$($p['run_id'])")
        }
        if (-not $row.Hash) {
            $problems.Add("record $seq has no hash")
        } elseif ((Get-AstroChainHash $p $row.PrevHash) -cne $row.Hash) {
            $problems.Add("record $seq was changed after it was written")
        }
        if ($seq -eq 1 -and $row.Hash -and $row.PrevHash -cne $script:AstroGenesisHash) {
            $problems.Add('record 1 does not start the chain')
        }
        if ($null -ne $previous -and $previous.Sequence + 1 -eq $seq -and $row.PrevHash -cne $previous.Hash) {
            $problems.Add("record $seq does not follow record $($previous.Sequence)")
        }
        $previous = $row
    }
    $first = $ordered[0].Sequence; $last = $ordered[-1].Sequence
    $gaps = @(for ($n = $first; $n -le $last; $n++) { if (-not $seen.ContainsKey($n)) { $n } })
    $unique = @($problems | Select-Object -Unique)
    return [pscustomobject]@{
        Ok            = ($gaps.Count -eq 0 -and $unique.Count -eq 0)
        Count         = $ordered.Count
        FirstSequence = $first
        LastSequence  = $last
        HeadHash      = $(if ($ordered[-1].Hash) { $ordered[-1].Hash } else { $null })
        Gaps          = $gaps
        Problems      = $unique
    }
}
