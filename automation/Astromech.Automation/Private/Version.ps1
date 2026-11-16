# Version.ps1 - the runbook version pin.
#
# A run can wait for days at a gate. If the runbook is edited meanwhile, the
# next job would carry on with code nobody approved - and PowerShell 7
# runbooks cannot be signed. So a run is pinned to a fingerprint of its
# runbook when it starts, and a later job with a different fingerprint is
# refused until an approver accepts the change (a "repin").
#
# The fingerprint is a SHA-256 over:
#   (declaration) the runbook id and, for each stage in order, its id,
#                 reversibility, gate, and a hash of its script blocks' text;
#   <file name>   the runbook file itself, when it can be read;
#   <sources>     any extra files or folders the author names;
#   (module)      this module's version;
#   (label)       the author's own version label, if given.
#
# Open spike question: can a job in the Automation sandbox read its own
# runbook file? Unknown. The safe answer is built in: the script blocks' text
# is hashed directly from memory, which needs no file. So the stage code is
# pinned either way; the file hash is a bonus that also covers helper
# functions written elsewhere in the runbook file.

function Get-AstroTextHash {
    # SHA-256 of text with line endings normalised, so a Windows checkout and
    # a Linux sandbox agree on the same file.
    param([string]$Text)
    return Get-AstroSha256 ($Text.Replace("`r`n", "`n").Replace("`r", "`n"))
}

function Get-AstroBlockText {
    # The text of a stage's script block ('' if none; a fixed string is itself).
    param($Block)
    if ($null -eq $Block) { return '' }
    return [string]$Block
}

function Get-AstroRunbookVersion {
    # Work out the fingerprint of a runbook. Returns
    # @{ Fingerprint; Label; Sources (name -> full hash); Manifest (name -> short hash) }.
    param($Runbook)
    $sources = @{}

    # The declaration, stage by stage.
    $stages = [System.Collections.Generic.List[object]]::new()
    foreach ($stage in $Runbook.Stages) {
        $code = Get-AstroTextHash ((Get-AstroBlockText $stage.Observe) + "`n--`n" + (Get-AstroBlockText $stage.Desired) +
            "`n--`n" + (Get-AstroBlockText $stage.Act))
        # The Busy block is part of the stage's code too. It is added only
        # when the stage has one, so a runbook without -Busy keeps exactly the
        # fingerprint it had before -Busy existed, and its waiting runs are
        # not stopped as "runbook changed".
        if ($null -ne $stage.Busy) {
            $code = Get-AstroTextHash ($code + "`n--`n" + (Get-AstroBlockText $stage.Busy))
        }
        # A ready-made stage (New-AstroRunbookStage, New-AstroScriptStage)
        # keeps what it was told in Spec: the child runbook and its
        # parameters, or the script, its arguments and the hash of each file.
        # Its Act block is module code, so without this an edit to those
        # values would not change the fingerprint. Added only when present,
        # like Busy, so existing runbooks keep their fingerprints.
        if ($stage.PSObject.Properties['Spec'] -and $stage.Spec) {
            $code = Get-AstroTextHash ($code + "`n--spec--`n" + [string]$stage.Spec)
        }
        $stages.Add(@($stage.Id, $stage.Reversibility, [bool]$stage.Gated, $code))
    }
    $sources['(declaration)'] = Get-AstroSha256 (ConvertTo-AstroJson @{ runbook_id = $Runbook.Id; stages = $stages })

    # The runbook file and any extra sources.
    $files = [System.Collections.Generic.List[object]]::new()
    if ($Runbook.Path -and (Test-Path -LiteralPath $Runbook.Path -PathType Leaf)) {
        $files.Add(@{ Name = (Split-Path $Runbook.Path -Leaf); Path = $Runbook.Path })
    }
    foreach ($source in $Runbook.Sources) {
        if (Test-Path -LiteralPath $source -PathType Container) {
            $root = (Resolve-Path -LiteralPath $source).Path
            foreach ($file in Get-ChildItem -LiteralPath $root -Recurse -File | Sort-Object FullName) {
                $relative = $file.FullName.Substring($root.Length).TrimStart('\', '/').Replace('\', '/')
                $files.Add(@{ Name = "$(Split-Path $root -Leaf)/$relative"; Path = $file.FullName })
            }
        } elseif (Test-Path -LiteralPath $source -PathType Leaf) {
            $files.Add(@{ Name = (Split-Path $source -Leaf); Path = (Resolve-Path -LiteralPath $source).Path })
        } else {
            throw (New-AstroException 'Version' "pinned runbook source not found: $source")
        }
    }
    foreach ($file in $files) {
        if ($sources.ContainsKey($file.Name)) { throw (New-AstroException 'Version' "two pinned runbook sources are both named '$($file.Name)'") }
        $sources[$file.Name] = Get-AstroTextHash ([System.IO.File]::ReadAllText($file.Path))
    }

    $sources['(module)'] = Get-AstroSha256 "Astromech.Automation $script:AstroVersion"
    if ($Runbook.Label) { $sources['(label)'] = Get-AstroSha256 $Runbook.Label }

    $whole = ConvertTo-AstroJson @{ format = 1; label = $Runbook.Label; sources = $sources }
    # Short per-source hashes are kept with the pin, only to say what changed.
    $manifest = @{}
    foreach ($name in $sources.Keys) { $manifest[$name] = $sources[$name].Substring(0, 16) }
    if ((ConvertTo-AstroJson $manifest).Length -gt 24000) { $manifest = @{} }
    return @{ Fingerprint = (Get-AstroSha256 $whole); Label = $Runbook.Label; Sources = $sources; Manifest = $manifest }
}

function Format-AstroVersion {
    # "1.4.0 (ab12cd34ef56)" or just "ab12cd34ef56".
    param([string]$Fingerprint, [string]$Label)
    $short = $Fingerprint.Substring(0, [Math]::Min(12, $Fingerprint.Length))
    if ($Label) { return "$Label ($short)" }
    return $short
}

function Get-AstroVersionChange {
    # The message for a run whose runbook is not the one it began with.
    param([hashtable]$Run, $Current)
    $names = @{ '(declaration)' = 'the stage declaration'; '(label)' = 'the version label'; '(module)' = 'the Astromech.Automation module' }
    $changes = [System.Collections.Generic.List[string]]::new()
    $pinned = $Run.runbook_sources
    if ($pinned -and $pinned.Count -gt 0) {
        $all = @($pinned.Keys) + @($Current.Manifest.Keys) | Sort-Object -Unique
        foreach ($name in $all) {
            $shown = if ($names.ContainsKey($name)) { $names[$name] } else { $name }
            if (-not $Current.Manifest.ContainsKey($name)) { $changes.Add("$shown removed") }
            elseif (-not $pinned.ContainsKey($name)) { $changes.Add("$shown added") }
            elseif ($pinned[$name] -cne $Current.Manifest[$name]) { $changes.Add("$shown changed") }
        }
    }
    $what = if ($changes.Count -gt 0) { ': ' + (($changes | Select-Object -First 6) -join ', ') } else { '' }
    return ("runbook '$($Run.runbook_id)' is not the code run $($Run.run_id) began with (began with " +
        "$(Format-AstroVersion $Run.runbook_version $Run.runbook_label), now " +
        "$(Format-AstroVersion $Current.Fingerprint $Current.Label)$what). Nothing was done. Put the old code back and " +
        'run again, start a new run id, or have an approver accept the change with Approve-AstroRepin')
}
