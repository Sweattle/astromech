# Core.ps1 - small helpers everything else leans on: errors, the clock, JSON
# and key encoding.
#
# Why these matter: the Python CLI and this module share one storage layout.
# For each to read the other's runs, the keys, the JSON text and the hashes
# must come out byte-for-byte the same. The helpers here are where that
# sameness is enforced.

# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

function New-AstroException {
    # Build an exception tagged with a "kind" (Fence, Replay, LockConflict...).
    # Why a tag and not custom classes: PowerShell classes defined in a module
    # are awkward to catch from a runbook, but a tag in .Data travels anywhere.
    param([string]$Kind, [string]$Message)
    $e = [System.InvalidOperationException]::new($Message)
    $e.Data['AstroKind'] = $Kind
    return $e
}

function Get-AstroErrorKind {
    # Read the kind tag back from a caught error ('' if it is not one of ours).
    param($ErrorRecord)
    $ex = if ($ErrorRecord -is [System.Exception]) { $ErrorRecord } else { $ErrorRecord.Exception }
    while ($null -ne $ex) {
        if ($ex.Data.Contains('AstroKind')) { return [string]$ex.Data['AstroKind'] }
        $ex = $ex.InnerException
    }
    return ''
}

function Get-AstroErrorText {
    # "TypeName: message" for an unexpected error, just the message for ours.
    param($ErrorRecord)
    $ex = if ($ErrorRecord -is [System.Exception]) { $ErrorRecord } else { $ErrorRecord.Exception }
    if (Get-AstroErrorKind $ex) { return $ex.Message }
    return "$($ex.GetType().Name): $($ex.Message)"
}

# --------------------------------------------------------------------------- #
# Clock
# --------------------------------------------------------------------------- #

function Wait-AstroInterval {
    # Wait between two looks at Azure. With the tests' fake clock nothing
    # sleeps: the clock is simply moved on, so a two-hour wait takes no time.
    param($Context, [int]$Seconds)
    if ($Context -and $Context.FakeClock) { $Context.FakeClock.Utc = ([datetime]$Context.FakeClock.Utc).AddSeconds($Seconds) }
    else { Start-Sleep -Seconds $Seconds }
}

function Get-AstroNow {
    # The current UTC time, cut to whole microseconds.
    # Why cut: Python datetimes hold microseconds, .NET holds 100 ns ticks.
    # The lease compares stored expiry times exactly, so both sides must store
    # a value the other can hold without rounding.
    # Tests put a fake clock in the context so expiry can be tested instantly.
    param($Context)
    $now = if ($Context -and $Context.FakeClock) { [datetime]$Context.FakeClock.Utc } else { [datetime]::UtcNow }
    $ticks = $now.Ticks - ($now.Ticks % 10)
    return [datetime]::new($ticks, [System.DateTimeKind]::Utc)
}

function Format-AstroIsoTime {
    # The same text Python's datetime.isoformat() gives for a UTC time.
    param([datetime]$Time)
    return $Time.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.ffffff'+00:00'", [cultureinfo]::InvariantCulture)
}

# --------------------------------------------------------------------------- #
# JSON, written exactly as Python's json.dumps writes it
# --------------------------------------------------------------------------- #

function ConvertTo-AstroJsonString {
    # One JSON string literal, escaped the way Python does it.
    param([string]$Text, [bool]$Unicode)
    $sb = [System.Text.StringBuilder]::new('"')
    foreach ($ch in $Text.ToCharArray()) {
        $code = [int]$ch
        switch ($code) {
            0x22 { [void]$sb.Append('\"'); continue }
            0x5C { [void]$sb.Append('\\'); continue }
            0x0A { [void]$sb.Append('\n'); continue }
            0x0D { [void]$sb.Append('\r'); continue }
            0x09 { [void]$sb.Append('\t'); continue }
            0x08 { [void]$sb.Append('\b'); continue }
            0x0C { [void]$sb.Append('\f'); continue }
            default {
                # Control characters are always escaped. Non-ASCII is escaped
                # only in "ASCII" mode (Python's ensure_ascii=True).
                if ($code -lt 0x20 -or (-not $Unicode -and $code -gt 0x7E)) {
                    [void]$sb.Append('\u').Append($code.ToString('x4'))
                } else {
                    [void]$sb.Append($ch)
                }
            }
        }
    }
    return $sb.Append('"').ToString()
}

function ConvertTo-AstroJson {
    # Serialise a value to JSON with sorted keys.
    #   -Compact : no spaces (Python separators=(",", ":")), used for hashing.
    #   -Unicode : keep non-ASCII as is (Python ensure_ascii=False).
    # Why not ConvertTo-Json: its spacing, escaping and key order differ from
    # Python's, and the audit hash chain is computed over this exact text.
    param($Value, [switch]$Compact, [switch]$Unicode)
    $comma = if ($Compact) { ',' } else { ', ' }
    $colon = if ($Compact) { ':' } else { ': ' }
    if ($null -eq $Value) { return 'null' }
    if ($Value -is [bool]) { if ($Value) { return 'true' } else { return 'false' } }
    if ($Value -is [string]) { return ConvertTo-AstroJsonString $Value $Unicode.IsPresent }
    if ($Value -is [int] -or $Value -is [long] -or $Value -is [byte] -or $Value -is [int16]) {
        return ([long]$Value).ToString([cultureinfo]::InvariantCulture)
    }
    if ($Value -is [double] -or $Value -is [decimal] -or $Value -is [single]) {
        return ([double]$Value).ToString('R', [cultureinfo]::InvariantCulture)
    }
    if ($Value -is [System.Collections.IDictionary]) {
        # Sort keys by code point, as Python does.
        $keys = [string[]]@($Value.Keys | ForEach-Object { [string]$_ })
        [array]::Sort($keys, [System.StringComparer]::Ordinal)
        $parts = foreach ($k in $keys) {
            (ConvertTo-AstroJsonString $k $Unicode.IsPresent) + $colon +
                (ConvertTo-AstroJson $Value[$k] -Compact:$Compact -Unicode:$Unicode)
        }
        return '{' + ($parts -join $comma) + '}'
    }
    if ($Value -is [System.Collections.IEnumerable]) {
        $parts = foreach ($item in $Value) { ConvertTo-AstroJson $item -Compact:$Compact -Unicode:$Unicode }
        return '[' + (@($parts) -join $comma) + ']'
    }
    return ConvertTo-AstroJsonString ([string]$Value) $Unicode.IsPresent
}

function ConvertFrom-AstroJsonElement {
    # Turn one parsed JSON element into plain PowerShell values.
    param([System.Text.Json.JsonElement]$Element)
    switch ($Element.ValueKind) {
        'Object' {
            # Case-sensitive keys, as JSON keys are.
            $map = [hashtable]::new([System.StringComparer]::Ordinal)
            foreach ($p in $Element.EnumerateObject()) { $map[$p.Name] = ConvertFrom-AstroJsonElement $p.Value }
            return $map
        }
        'Array' {
            $list = [System.Collections.Generic.List[object]]::new()
            foreach ($item in $Element.EnumerateArray()) { $list.Add((ConvertFrom-AstroJsonElement $item)) }
            # The leading comma stops PowerShell unrolling the array.
            return , $list.ToArray()
        }
        'String' { return $Element.GetString() }
        'Number' {
            $whole = [long]0
            if ($Element.TryGetInt64([ref]$whole)) { return $whole }
            return $Element.GetDouble()
        }
        'True' { return $true }
        'False' { return $false }
        default { return $null }
    }
}

function ConvertFrom-AstroJson {
    # Parse JSON text. Returns $null (never throws) when -Quiet and it is bad.
    # Why not ConvertFrom-Json: it silently turns date-looking strings into
    # DateTime values, which would change the text we later hash.
    param([string]$Text, [switch]$Quiet)
    try {
        $doc = [System.Text.Json.JsonDocument]::Parse($Text)
        try { return ConvertFrom-AstroJsonElement $doc.RootElement } finally { $doc.Dispose() }
    } catch {
        if ($Quiet) { return $null }
        throw
    }
}

function Get-AstroSha256 {
    # Lower-case hex SHA-256 of a string (as UTF-8) or of bytes.
    param($Data)
    $bytes = if ($Data -is [byte[]]) { $Data } else { [System.Text.Encoding]::UTF8.GetBytes([string]$Data) }
    return [System.Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
}

# --------------------------------------------------------------------------- #
# Keys (the same encoding as the Python CLI's tablekeys.py)
# --------------------------------------------------------------------------- #

function ConvertTo-AstroKeySegment {
    # Make any string safe to use as an Azure Table PartitionKey or RowKey.
    # Table storage forbids / \ # ? and control characters, and a resource id
    # is full of slashes. Each unsafe character (and % itself) becomes %XX.
    # The encoding can be reversed, so two different inputs can never land on
    # the same row.
    param([string]$Value)
    $sb = [System.Text.StringBuilder]::new()
    foreach ($ch in $Value.ToCharArray()) {
        $code = [int]$ch
        $unsafe = $ch -eq '%' -or $ch -eq '/' -or $ch -eq '\' -or $ch -eq '#' -or $ch -eq '?' -or
            $code -lt 0x20 -or ($code -ge 0x7F -and $code -lt 0xA0)
        if ($unsafe) { [void]$sb.Append('%').Append($code.ToString('X2')) } else { [void]$sb.Append($ch) }
    }
    $encoded = $sb.ToString()
    if ($encoded.Length -gt 1024) {
        throw (New-AstroException 'Key' "encoded key segment is $($encoded.Length) chars (max 1024)")
    }
    return $encoded
}

function Test-AstroId {
    # Runbook ids and stage ids: lowercase letters, digits and "-", so the "|"
    # separator used inside keys can never appear in them.
    param([string]$Value)
    return $Value -cmatch '^[a-z0-9][a-z0-9-]{0,62}$'
}

function Get-AstroRunKey {
    # "runbook_id|run_id" - names one run. "|" is reserved in both parts.
    param([string]$RunbookId, [string]$RunId)
    if (-not $RunbookId -or -not $RunId) { throw (New-AstroException 'Key' 'runbook id and run id must not be empty') }
    if ($RunbookId.Contains('|') -or $RunId.Contains('|')) {
        throw (New-AstroException 'Key' "run key parts must not contain '|': $RunbookId / $RunId")
    }
    return "$RunbookId|$RunId"
}

function Get-AstroLedgerKey {
    # "runbook_id|run_id|stage|resource_id" - names one stage of one run.
    param([string]$RunbookId, [string]$RunId, [string]$StageId, [string]$ResourceId)
    if ($ResourceId.Contains('|')) { throw (New-AstroException 'Key' "resource id must not contain '|': $ResourceId") }
    return "$(Get-AstroRunKey $RunbookId $RunId)|$StageId|$ResourceId"
}

function Get-AstroAuditBlobName {
    # "<runbook_id>/<run_id>.jsonl", each part percent-encoded (reversible).
    param([string]$RunbookId, [string]$RunId)
    return "$([uri]::EscapeDataString($RunbookId))/$([uri]::EscapeDataString($RunId)).jsonl"
}
