# Runner.ps1 - runs a runbook's stages and owns every safety step.
#
# A runbook author writes only stages. For each stage they say:
#   Observe - what does the world look like now?   (optional)
#   Desired - what should it look like when done?  (optional)
#   Act     - make it so.
# Everything else is done here, in this order, for every job:
#
#   1. open (or re-open) the run record, pinned to the runbook's fingerprint
#   2. take the resource's lease; refuse to go on if the runbook code changed
#   3. walk the stages in order, skipping ones the ledger shows completed
#   4. stop at a gated stage that has no approval
#   5. stop cleanly BETWEEN stages when the job's time budget is nearly spent
#   6. write the intent to the ledger, then run the stage at most once
#   7. write an audit record for every outcome
#   8. release the lease
#
# Running the same run id again is always safe: finished stages are skipped
# and an irreversible stage whose outcome is unknown is never started again.
#
# The audit trail is caught up, not just appended to. The ledger is written
# before the audit record that describes it. If the audit store fails right
# after a stage acted, the stage is done but its record is missing. The run
# stops as "indeterminate"; the next job sees the gap and writes the missing
# record, marked as recorded late.

# How a job's outcome maps to a number, the same numbers as the Python CLI
# ("paused", 6, means "nothing is wrong, start another job with the same run
# id": the job ran low on time, Azure is still working on a step, or the lease
# could not be stretched to cover the next stage).
$script:AstroExitCodes = @{
    'succeeded'            = 0
    'failed'               = 1
    'waiting-for-approval' = 2
    'indeterminate'        = 3
    'lease-lost'           = 3
    'busy'                 = 4
    'runbook-changed'      = 5
    'paused'               = 6
}

# Markers saved on a ledger record once a stage's Act has returned. A job
# that crashes after Act but before "completed" finds the marker and knows
# the step finished, so it never runs Act again.
$script:AstroSyncDone = 'astromech:sync-done:'
$script:AstroSyncFailed = 'astromech:sync-failed:'

# The handle of a request Azure has accepted but not finished: the Azure
# Resource Manager "async operation" URL (the Azure-AsyncOperation or Location
# header of a 202 answer). A stage saves it with Save-AstroOperation the
# moment Azure accepts, so a job that dies during the wait leaves proof that
# the request landed, and somewhere to ask how it went. It is kept in the same
# ledger column as the markers above, with this prefix to tell them apart.
# The Python CLI uses the same prefix, so each tool can read the other's rows.
$script:AstroArmOperation = 'astromech:arm-op:'

# The stage whose Act block is running right now: @{ S; Record }, or $null
# between stages. Save-AstroOperation is called from inside Act with no
# arguments about the run, so it finds the run here.
$script:AstroActive = $null

function Get-AstroSavedOperation {
    # The URL saved by Save-AstroOperation, if this ledger marker holds one;
    # otherwise $null (no marker, or one of the "Act finished" markers).
    param($Marker)
    $text = [string]$Marker
    if ($text.StartsWith($script:AstroArmOperation)) { return $text.Substring($script:AstroArmOperation.Length) }
    return $null
}

# --------------------------------------------------------------------------- #
# Audit helpers
# --------------------------------------------------------------------------- #

function Write-AstroAudit {
    # Build one audit record for a run and append it. Throws if the write fails.
    # $Options may hold: Record (a ledger record), Approval, Before, After,
    # LedgerRef, OutputText.
    param($Context, [hashtable]$Run, [int]$Token, $Stage, [string]$Action, [hashtable]$Options = @{})
    $ledger = $Options.Record
    $approval = $Options.Approval
    $after = $Options.After
    if ($null -eq $after -and $ledger) { $after = $ledger.post_condition }
    if ($Options.OutputText) { $after = if ($after) { "$after`n$($Options.OutputText)" } else { $Options.OutputText } }
    $before = $Options.Before
    if ($null -eq $before -and $ledger) { $before = $ledger.observed_pre_state }
    $ref = $Options.LedgerRef
    if (-not $ref) { $ref = if ($ledger) { $ledger.key } else { $Run.key } }
    $record = @{
        runbook_id          = $Run.runbook_id
        run_id              = $Run.run_id
        stage               = $(if ($Stage) { $Stage.Id } else { $null })
        stage_reversibility = $(if ($Stage) { $Stage.Reversibility } else { $null })
        stage_gated         = $(if ($Stage) { [bool]$Stage.Gated } else { $null })
        action              = $Action
        # What was asked for, so the record stands alone.
        request_claims      = ConvertTo-AstroJson @{
            resource_id       = $Run.resource_id
            parameters        = $Run.parameters
            runbook_version   = $Run.runbook_version
            astromech_version = "Astromech.Automation/$script:AstroVersion"
        }
        # The person behind the action: the approver if there is one,
        # otherwise whoever started the run.
        human_identity      = $(if ($approval) { [string]$approval.approved_by } else { [string]$Run.started_by })
        workload_identity   = Get-AstroWorkloadIdentity $Context
        approval_ref        = $(if ($approval) { [string]$approval.reference } else { '' })
        fencing_token       = $Token
        before_state        = $before
        after_state         = $after
        rpo_snapshot        = $null
        artifact_digests    = @()
        native_exit_codes   = @()
        ledger_ref          = $ref
        emitted_at          = Format-AstroIsoTime (Get-AstroNow $Context)
    }
    [void](Add-AstroAuditRecord $Context $record)
}

function Write-AstroAuditSafe {
    # Write-AstroAudit, but return why it failed ($null on success) instead of
    # throwing. Most audit writes must not hide the outcome they describe.
    param($Context, [hashtable]$Run, [int]$Token, $Stage, [string]$Action, [hashtable]$Options = @{})
    try { Write-AstroAudit $Context $Run $Token $Stage $Action $Options; return $null }
    catch { return Get-AstroErrorText $_ }
}

function Get-AstroAuditNote {
    param($ErrorText)
    if ($null -eq $ErrorText) { return '' }
    return "; its audit record could not be written ($ErrorText)"
}

function Get-AstroAuditFailed {
    param([string]$What, $ErrorText)
    return "$What ($ErrorText). Fix the audit store, then run the same run id again: nothing is done twice, and the missing record is written then"
}

function Get-AstroTrailKey {
    param([string]$Action, [string]$Ref, $StageId)
    return "$Action`n$Ref`n$StageId"
}

# --------------------------------------------------------------------------- #
# Running one stage's script blocks
# --------------------------------------------------------------------------- #

function Test-AstroProgramStderr {
    # True for an error record that is only a line a program wrote to its stderr.
    # A block may report such a record as an error of its own (Write-Error). It
    # then keeps its id but names Write-Error as its activity, so it does count.
    param([System.Management.Automation.ErrorRecord]$Record)
    return $Record.FullyQualifiedErrorId -in 'NativeCommandError', 'NativeCommandErrorMessage' -and -not $Record.CategoryInfo.Activity
}

function Show-AstroBlockError {
    # Pass on an error record that was read from a block's error stream, at once:
    # the block may throw next, and this may be the only line that says why.
    param([System.Management.Automation.ErrorRecord]$Record)
    if (Test-AstroProgramStderr $Record) {
        # Only text. The warning stream is one that an Automation job shows.
        # Whatever the runbook prefers, it must not stop the block.
        Write-Warning "$Record" -WarningAction Continue
        return
    }
    # Write-Error signs the error with this file's name, so say where it came from.
    # It also adds it to $Error, where the error is already: undo that, because
    # the block may be counting.
    $where = $Record.InvocationInfo.PositionMessage
    if ($Record.InvocationInfo.ScriptName -eq $PSCommandPath) {
        # The block called Write-Error itself, and PowerShell names the line that
        # called the block. The first line of the stack is the one inside it.
        $where = "$($Record.ScriptStackTrace)".Split("`n")[0].Trim()
        # A block inside a block (a child runbook's parameter, inside Act): this
        # function has been here before and has said where.
        if ($where.StartsWith("at $($MyInvocation.MyCommand.Name),")) { $where = '' }
    }
    $origin = @{
        Exception = $Record.Exception
        Message   = $(if ($where) { "$Record`n$where" } else { "$Record" })
        ErrorId   = $Record.FullyQualifiedErrorId
        Category  = $Record.CategoryInfo.Category
    }
    $newest = if ($global:Error.Count) { $global:Error[0] } else { $null }
    Write-Error @origin -TargetObject $Record.TargetObject -ErrorAction Continue
    if ($global:Error.Count -and -not [object]::ReferenceEquals($global:Error[0], $newest)) { $global:Error.RemoveAt(0) }
}

function Invoke-AstroAuthorBlock {
    # Run a script block from the runbook and return what it printed. Every error
    # it reported without stopping is added to $Problems.
    #
    # Why: most cmdlets, Az ones included, report a refusal as an error that
    # does not stop the script. The block then carries on and returns. A change
    # Azure refused would be recorded as done, and a read that failed would be
    # taken for an answer. The module's own "Stop" preference does not reach a
    # script block written in a runbook, and setting it for the block would
    # still miss cmdlets written as script functions, so the error stream is
    # read instead.
    #
    # An error that the block handled never gets here: one caught by try/catch,
    # silenced with -ErrorAction SilentlyContinue, or sent to $null (2>$null).
    # Nor does what a program writes to stderr count: many, az included, write
    # notes and progress there.
    param([scriptblock]$Block, $StageContext, [System.Collections.Generic.List[object]]$Problems)
    # The block may print an error record it has caught, so the type alone does
    # not tell the two streams apart. What it prints is wrapped before they merge.
    & { & $Block $StageContext | ForEach-Object { @{ AstroPrinted = $_ } } } 2>&1 | ForEach-Object {
        if ($_ -isnot [System.Management.Automation.ErrorRecord]) { , $_.AstroPrinted; return }   # the comma keeps an array in one piece
        if (-not (Test-AstroProgramStderr $_)) { $Problems.Add($_) }
        Show-AstroBlockError $_
    }
}

function Assert-AstroNoProblem {
    # Throw if a block (-Act, say) reported an error without stopping.
    param([string]$Name, [System.Collections.Generic.List[object]]$Problems)
    if ($Problems.Count -eq 0) { return }
    $more = if ($Problems.Count -gt 1) { " (and $($Problems.Count - 1) more, in the job's error stream)" } else { '' }
    throw "$Name reported an error but carried on: $(Get-AstroErrorText $Problems[0])$more"
}

function Read-AstroAuthorBlock {
    # Run a block that answers a question (Observe, Desired, Busy) and return what
    # it printed. Throws if it reported an error: what it says then is a guess.
    param([string]$Name, [scriptblock]$Block, $StageContext)
    $problems = [System.Collections.Generic.List[object]]::new()
    $out = @(Invoke-AstroAuthorBlock $Block $StageContext $problems)
    Assert-AstroNoProblem $Name $problems
    return $out
}

function Invoke-AstroBlock {
    # Run a block that gives a value and return it as text. A fixed string is
    # returned as is; no block returns $null. $Name is for the error message.
    param([string]$Name, $Block, $StageContext)
    if ($null -eq $Block) { return $null }
    if ($Block -isnot [scriptblock]) { return [string]$Block }
    return ((Read-AstroAuthorBlock $Name $Block $StageContext | ForEach-Object { "$_" }) -join "`n")
}

function Get-AstroObserved {
    # Run the current stage's Observe block and return what it reports, as
    # text. The lease is always checked first. A stage with no Observe block
    # reports a fixed text.
    param($S)
    Assert-AstroLeaseNotLost $S.Ctx $S.Keeper   # it only looks
    if ($null -eq $S.Stage.Observe) { return 'not-observed' }
    return Invoke-AstroBlock 'Observe' $S.Stage.Observe $S.StageContext
}

function Test-AstroBusy {
    # Ask the current stage's Busy block whether the resource is in the middle
    # of a change. Returns $true (still changing), $false (settled), or $null
    # when the stage has no Busy block and so cannot tell.
    param($S)
    # No Busy block is "cannot tell", which is not the same as "idle".
    if ($null -eq $S.Stage.Busy) { return $null }
    # Reading is harmless, but a job that lost the lease should stop, not look.
    Assert-AstroLeaseNotLost $S.Ctx $S.Keeper
    $out = @(Read-AstroAuthorBlock 'Busy' $S.Stage.Busy $S.StageContext)
    $answer = if ($out.Count -gt 0) { $out[-1] } else { $null }
    # Be strict. In PowerShell the text 'False' counts as true, so a block
    # that returns text by mistake would be read the wrong way round, and
    # this answer decides whether a job keeps waiting.
    if ($answer -isnot [bool]) {
        throw (New-AstroException 'BadBusy' "stage '$($S.Stage.Id)': the Busy block must return `$true or `$false")
    }
    return $answer
}

function Complete-AstroOrFail {
    # Mark the stage completed, or failed if the observed result is not what
    # the intent promised. Never leaves it hanging "in-progress".
    param($S, [hashtable]$Record, [string]$Observed)
    try {
        return Update-AstroLedger $S.Ctx $Record complete $S.Token $Observed
    } catch {
        if ((Get-AstroErrorKind $_) -ne 'PostCondition') { throw }
        return Update-AstroLedger $S.Ctx $Record fail $S.Token "post-condition-failed: $($_.Exception.Message)"
    }
}

function Add-AstroLedgerNote {
    # Save why an in-progress stage is stuck. Best effort against a race.
    param($S, [hashtable]$Record, [string]$Text)
    try { return Update-AstroLedger $S.Ctx $Record note $S.Token $Text }
    catch {
        if ((Get-AstroErrorKind $_) -ne 'Replay') { throw }
        $now = Get-AstroLedgerRecord $S.Ctx $Record.runbook_id $Record.run_id $Record.stage $Record.resource_id
        if ($now) { return $now } else { return $Record }
    }
}

function Show-AstroActOutput {
    # Keep a short copy of what the stage printed, for the audit record, and
    # show it in the job log (capped: a job stream holds only 1 MiB).
    param($S, [object[]]$Output)
    $lines = @($Output | ForEach-Object { "$_" })
    if ($lines.Count -eq 0) { return }
    $text = $lines -join "`n"
    $S.OutputText = if ($text.Length -gt 2000) { $text.Substring(0, 2000) + ' ...[cut]' } else { $text }
    $shown = if ($text.Length -gt 16000) { $text.Substring(0, 16000) + "`n...[output cut at 16000 characters]" } else { $text }
    & $S.Say $shown
}

function Invoke-AstroAct {
    # Run the stage's Act block - the one place side effects happen.
    # The record is already "in-progress" when this is called.
    param($S, $Stage, $StageContext, [hashtable]$Record, $Desired)

    # The "still mine?" check right before the side effect. If the lease is
    # gone, nothing has been started, so the record goes back to "intended"
    # for the next holder.
    try { Assert-AstroLease $S.Ctx $S.Keeper }
    catch {
        $why = $_.Exception.Message
        $unchecked = (Get-AstroErrorKind $_) -eq 'LeaseCheck'
        try { [void](Update-AstroLedger $S.Ctx $Record reopen $S.Token "no lease to act on, operation not started: $why") } catch { }
        # A lease that could not be checked may well be ours: safe to run again.
        if ($unchecked) { throw (New-AstroException 'NotStarted' $why) }
        throw
    }

    try {
        # Tell Save-AstroOperation which stage is acting, for exactly as long
        # as Act runs. "finally" clears it even when Act throws, so a later
        # stage can never save a URL onto this stage's record.
        $script:AstroActive = @{ S = $S; Record = $Record }
        $problems = [System.Collections.Generic.List[object]]::new()
        # Collected line by line: if Act throws, what it printed first (an id
        # to look the change up by, say) is what a person needs most.
        $output = [System.Collections.Generic.List[object]]::new()
        try { Invoke-AstroAuthorBlock $Stage.Act $StageContext $problems | ForEach-Object { $output.Add($_) } }
        finally {
            $script:AstroActive = $null
            Show-AstroActOutput $S $output.ToArray()
        }
        Assert-AstroNoProblem 'Act' $problems
    } catch {
        $kind = Get-AstroErrorKind $_
        $text = $_.Exception.Message
        if ($kind -eq 'NotStarted') {
            # The author told us nothing was started (Stop-AstroStage
            # -NotStarted). Safe to try again: back to "intended".
            [void](Update-AstroLedger $S.Ctx $Record reopen $S.Token "rejected before anything started: $text")
            throw
        }
        if ($kind -eq 'Rejected') {
            # The author told us it was definitely refused (Stop-AstroStage
            # -Rejected). Save that, then mark the stage failed.
            $Record = Update-AstroLedger $S.Ctx $Record token $S.Token "$script:AstroSyncFailed$text"
            return Update-AstroLedger $S.Ctx $Record fail $S.Token "rejected: $text"
        }
        # Anything else: we do not know whether the change happened. Leave the
        # record "in-progress" (never failed, never run again by itself) and
        # save the reason so status shows why.
        [void](Add-AstroLedgerNote $S $Record "the step threw an error, outcome unknown: $(Get-AstroErrorText $_)")
        throw
    }

    # Did Act save an operation URL (Save-AstroOperation)? Then Azure has
    # accepted a request that may still be running. Act may have waited for it
    # itself, or it may have returned straight away and left the waiting to
    # us. Either way the same routine settles it: look at the world, ask
    # Azure, wait if needed. The URL stays on the record meanwhile, so a job
    # that dies during the wait can be picked up by the next one.
    $now = Get-AstroLedgerRecord $S.Ctx $Record.runbook_id $Record.run_id $Record.stage $Record.resource_id
    $saved = if ($now) { Get-AstroSavedOperation $now.lro_token } else { $null }
    if ($saved) { return Wait-AstroOperation $S $now $Desired $saved -ActReturned }

    # Act returned: save the "it finished" marker BEFORE checking the result.
    # If the job dies between here and "completed", the next job finds the
    # marker and goes straight to checking, without running Act again.
    $Record = Update-AstroLedger $S.Ctx $Record token $S.Token "$script:AstroSyncDone$($Stage.Id)"
    # Act says it has finished. If the stage has a Busy block and the resource
    # is still mid-change, Act only STARTED something slow (Azure accepted the
    # request but gave no operation URL to save). Checking the result now
    # would fail a change that is still on its way, so wait for the resource
    # to settle first. If the job dies or runs out of time here, the next job
    # comes back to this same point through the marker just saved.
    Wait-AstroWhileBusy $S
    return Complete-AstroOrFail $S $Record (Get-AstroObserved $S)
}

function Get-AstroArmState {
    # Read Azure's answer to a GET of a saved operation URL. Returns
    # @{ State = 'running' | 'succeeded' | 'failed' | 'gone' | 'unknown'; Detail }.
    #
    # Azure answers in one of two styles, and both are handled:
    #   Azure-AsyncOperation URL: HTTP 200 with a JSON body whose "status" is
    #     Succeeded, Failed, Canceled, or something else ("InProgress",
    #     "Updating"...) while it is still working.
    #   Location URL: HTTP 202 while it is still working, then 200 or 204.
    #
    # 404 and 410 are 'gone': Azure keeps an operation's record only for a while.
    # Anything else that is not a clear answer is 'unknown', never a guess:
    # 'failed' would condemn a change that may yet finish, and 'succeeded'
    # would skip the wait. (The Python CLI's arm_operation_status is the twin.)
    param([int]$StatusCode, $Content)
    if ($StatusCode -eq 202) { return @{ State = 'running'; Detail = $null } }
    if ($StatusCode -eq 204) { return @{ State = 'succeeded'; Detail = $null } }
    if ($StatusCode -eq 200) {
        $status = $null; $errorInfo = $null
        $text = [string]$Content
        if ($text.Trim()) {
            try { $parsed = $text | ConvertFrom-Json -AsHashtable -ErrorAction Stop }
            catch { return @{ State = 'unknown'; Detail = 'the answer was not JSON' } }
            if ($parsed -is [System.Collections.IDictionary]) {
                # Azure is not consistent about the case of property names.
                foreach ($name in @($parsed.Keys)) {
                    if ("$name" -ieq 'status') { $status = $parsed[$name] }
                    if ("$name" -ieq 'error') { $errorInfo = $parsed[$name] }
                }
            }
        }
        # A Location URL answers 200 with the finished resource (or nothing)
        # and no status: that means done.
        if ($status -isnot [string] -or -not $status.Trim()) { return @{ State = 'succeeded'; Detail = $null } }
        $word = $status.Trim()
        if ($word -ieq 'Succeeded') { return @{ State = 'succeeded'; Detail = $null } }
        if ($word -in 'Failed', 'Canceled', 'Cancelled') {
            # Add Azure's own reason when it gave one.
            $detail = $word
            if ($errorInfo -is [System.Collections.IDictionary]) {
                $parts = @()
                foreach ($want in 'code', 'message') {
                    foreach ($name in @($errorInfo.Keys)) { if ("$name" -ieq $want -and $errorInfo[$name]) { $parts += [string]$errorInfo[$name] } }
                }
                if ($parts) { $detail = "${word}: $($parts -join ': ')" }
            }
            return @{ State = 'failed'; Detail = $detail }
        }
        # Any other status is a way of saying "not finished yet".
        return @{ State = 'running'; Detail = $word }
    }
    # Azure only keeps an operation's record for a while.
    if ($StatusCode -in 404, 410) { return @{ State = 'gone'; Detail = "Azure no longer has the operation (HTTP $StatusCode)" } }
    return @{ State = 'unknown'; Detail = "HTTP $StatusCode" }
}

# An Automation job, as Resource Manager names it. A child runbook stage
# (New-AstroRunbookStage) saves the URL of the job it starts, and that URL
# answers in its own way (see Get-AstroJobState), so it is told apart by its
# shape. The Python CLI's automation_jobs.JOB_PATH is the twin.
$script:AstroJobPath = '(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Automation/automationAccounts/[^/]+/jobs/[^/]+$'

function Test-AstroJobUrl {
    # True when a saved URL is an Automation job rather than an async operation.
    param([string]$Url)
    try { return ([uri]$Url).AbsolutePath -match $script:AstroJobPath } catch { return $false }
}

function Get-AstroJobState {
    # Read Resource Manager's answer to a GET of an Automation job. Returns
    # @{ State = 'running' | 'succeeded' | 'failed' | 'stuck' | 'gone' | 'unknown'; Detail }.
    #
    # The job's properties.status is one of the values the Job REST API lists:
    #   Completed                      -> succeeded
    #   Failed, Stopped                -> failed (Failed carries the exception)
    #   Suspended, Blocked, Disconnected
    #                                  -> stuck: the job will not finish by
    #                                     itself; a person must resume or stop it
    #   anything else (New, Activating, Running, Resuming, Suspending,
    #   Stopping, Removing)            -> running
    # As for any operation, an answer that is not clear is 'unknown', never a
    # guess. 404 is 'gone': Azure has no job by that name: it was never created, or
    # it is older than Automation keeps jobs. (The Python CLI's
    # automation_job_status is the twin.)
    param([int]$StatusCode, $Content)
    if ($StatusCode -in 404, 410) {
        return @{ State = 'gone'; Detail = "Azure has no such Automation job (HTTP $StatusCode): it was never created, or it is older than Automation keeps jobs" }
    }
    if ($StatusCode -ne 200) { return @{ State = 'unknown'; Detail = "HTTP $StatusCode" } }
    try { $parsed = ([string]$Content) | ConvertFrom-Json -AsHashtable -ErrorAction Stop }
    catch { return @{ State = 'unknown'; Detail = 'the answer was not JSON' } }
    $status = $null; $exception = $null
    if ($parsed -is [System.Collections.IDictionary]) {
        foreach ($name in @($parsed.Keys)) {
            if ("$name" -ieq 'properties' -and $parsed[$name] -is [System.Collections.IDictionary]) {
                $props = $parsed[$name]
                foreach ($inner in @($props.Keys)) {
                    if ("$inner" -ieq 'status') { $status = $props[$inner] }
                    if ("$inner" -ieq 'exception') { $exception = $props[$inner] }
                }
            }
        }
    }
    if ($status -isnot [string] -or -not $status.Trim()) { return @{ State = 'unknown'; Detail = 'the job has no status' } }
    $word = $status.Trim()
    if ($word -ieq 'Completed') { return @{ State = 'succeeded'; Detail = $null } }
    # "Failed, waiting for resources" (the fair share limit, three times) is
    # a failure too, so "Failed" and any "Failed, ..." status are one.
    if ($word -imatch '^Failed(,|$)') {
        $why = if ($exception) { "child job Failed: $exception" } else { 'child job Failed' }
        # Keep the reason short: it goes into the ledger and the summary line.
        if ($why.Length -gt 500) { $why = $why.Substring(0, 500) + ' ...[cut]' }
        return @{ State = 'failed'; Detail = $why }
    }
    if ($word -ieq 'Stopped') { return @{ State = 'failed'; Detail = 'child job was Stopped' } }
    if ($word -in 'Suspended', 'Blocked', 'Disconnected') {
        return @{ State = 'stuck'; Detail = "child job is $word; it will not finish by itself. Resume or stop it in the Automation account, then run the same run id again" }
    }
    return @{ State = 'running'; Detail = "child job is $word" }
}

function Read-AstroSavedState {
    # Ask the saved URL how its operation is getting on. Returns
    # @{ State; Detail } (see Get-AstroArmState and Get-AstroJobState).
    param($S, $Url)
    Assert-AstroLeaseNotLost $S.Ctx $S.Keeper
    try {
        $answer = Read-AstroOperation $S.Ctx $Url
        # An Automation job answers differently from an async operation.
        if (Test-AstroJobUrl $Url) { return Get-AstroJobState $answer.StatusCode $answer.Content }
        return Get-AstroArmState $answer.StatusCode $answer.Content
    } catch {
        # Could not ask (no sign-in here, network trouble): "do not know".
        return @{ State = 'unknown'; Detail = Get-AstroErrorText $_ }
    }
}

# How many looks in a row without an answer it takes to believe there is none. One
# throttled or dropped request must not settle a stage, or end a wait. (The
# Python CLI's _LOOKS_WITHOUT_ANSWER is the twin.)
$script:AstroLooksWithoutAnswer = 3

function New-AstroBusyMemory {
    # What the Busy block has said so far in one wait (see Read-AstroBusy).
    # Failures counts those in a row; the caller clears it when the URL answers.
    return @{ SaidRunning = $false; Failures = 0 }
}

function Read-AstroBusy {
    # Ask the Busy block. Returns @{ Answer; Trouble }: $true, $false or $null
    # (cannot tell), and why it failed, if it did.
    #
    # A failure is "cannot tell" while the saved URL is silent too (-UrlIsSilent):
    # both ask Azure, so both fail when Azure is out of reach. It is also forgiven
    # for a few looks once the block has said "running". Any other time it is an
    # error, because the block may be the only witness there is.
    # (The Python CLI's _BusyCheck is the twin.)
    param($S, [hashtable]$Memory, [switch]$UrlIsSilent)
    try { $answer = Test-AstroBusy $S }
    catch {
        # A wrong answer ('BadBusy') is the author's mistake.
        if ((Get-AstroErrorKind $_) -in 'LeaseLost', 'BadBusy') { throw }
        $Memory.Failures++
        $passing = $Memory.SaidRunning -and $Memory.Failures -lt $script:AstroLooksWithoutAnswer
        if (-not $UrlIsSilent -and -not $passing) { throw }
        return @{ Answer = $null; Trouble = "the Busy block failed: $(Get-AstroErrorText $_)" }
    }
    $Memory.Failures = 0
    if ($answer -eq $true) { $Memory.SaidRunning = $true }
    return @{ Answer = $answer; Trouble = $null }
}

function Test-AstroSilenceBelieved {
    # Whether to stop waiting after $Looks looks in a row at which nothing said
    # that Azure is working on the stage. $Url is what the saved URL gave:
    # 'unknown' (it could not be asked), 'gone', or '' when there is no URL to ask.
    # -Idle is the Busy block saying so; without it, the block could not tell.
    # (The Python CLI's _silence_is_believed is the twin.)
    param([string]$Url, [int]$Looks, [switch]$Idle, [switch]$UrlSaidRunning, [switch]$BusySaidRunning)
    $enough = $Looks -ge $script:AstroLooksWithoutAnswer
    switch ($Url) {
        # "Idle" does not outweigh it: the resource may not show the change yet.
        'unknown' { return $enough -and -not $UrlSaidRunning -and ($Idle -or -not $BusySaidRunning) }
        'gone' { return $Idle -or ($enough -and -not $BusySaidRunning) }
        '' { return $Idle -or -not $BusySaidRunning }
        default { throw "unexpected state of a saved URL: $Url" }
    }
}

function Get-AstroSettledLook {
    # Look at Azure, waiting between looks, until it is no longer working on the
    # stage. Returns @{ What; Detail }. What is one of:
    #   succeeded, failed   Azure's own verdict
    #   stuck               a child job that will not finish without a person
    #   settled             the Busy block says the resource is not changing;
    #                       this says nothing about how the change went
    #   unread              the saved URL could not be asked
    #   unknown             nothing could answer: no URL Azure still knows, and
    #                       no Busy block
    #
    # The saved URL is the best witness: it speaks for this very request. The
    # Busy block only knows about the resource.
    #
    # Throws 'StillRunning' when the stage's MaxMinutes are used up and Azure
    # was working when it last answered.
    # (The Python CLI's _look_until_settled is the twin.)
    param($S, $Url)
    $memory = New-AstroBusyMemory
    $urlSaidRunning = $false
    $looks = 0   # in a row, at which nothing said "running"
    while ($true) {
        $state = ''; $detail = $null
        if ($Url) { $said = Read-AstroSavedState $S $Url; $state = $said.State; $detail = $said.Detail }
        if ($state -in 'succeeded', 'failed', 'stuck') { return @{ What = $state; Detail = $detail } }
        $noAnswer = if ($state -eq 'unknown') { 'unread' } else { 'unknown' }
        if ($state -eq 'running') { $urlSaidRunning = $true; $looks = 0; $memory.Failures = 0 }
        else {
            $busy = Read-AstroBusy $S $memory -UrlIsSilent:($state -eq 'unknown')
            $detail = (@($detail, $busy.Trouble) | Where-Object { $_ }) -join '; '
            $looks = if ($busy.Answer -eq $true) { 0 } else { $looks + 1 }
            $idle = $busy.Answer -eq $false
            if ($looks -and (Test-AstroSilenceBelieved $state $looks -Idle:$idle -UrlSaidRunning:$urlSaidRunning -BusySaidRunning:$memory.SaidRunning)) {
                return @{ What = $(if ($idle) { 'settled' } else { $noAnswer }); Detail = $detail }
            }
        }
        # Never heard that it is working, and no time to ask again. Say so now:
        # with a short limit every job would end here, "paused" for ever.
        if (-not ($urlSaidRunning -or $memory.SaidRunning) -and -not (Test-AstroPauseFits $S)) {
            return @{ What = $noAnswer; Detail = $detail }
        }
        # Wait one interval and look again, until the time allowed runs out.
        Wait-AstroPause $S $detail -Silent:($looks -gt 0)
    }
}

function Test-AstroPauseFits {
    # True while another polling interval fits in the stage's MaxMinutes.
    #
    # The limit counts from when the stage started, so Act's own time and the
    # waiting together stay inside MaxMinutes (which the lease was stretched
    # to cover before the stage began).
    param($S)
    $deadline = ([datetime]$S.StageStartedAt).AddMinutes($S.Stage.MaxMinutes)
    return (Get-AstroNow $S.Ctx).AddSeconds((Get-AstroPollSeconds $S)) -le $deadline
}

function Get-AstroPollSeconds {
    param($S)
    return [math]::Max(1, [int]$S.Ctx.PollSeconds)
}

function Wait-AstroPause {
    # Wait one polling interval while Azure works on the current stage.
    # Throws 'StillRunning' instead when another interval would pass the
    # stage's time limit; the caller ends the job "paused". -Silent says that
    # Azure was working when it last answered but cannot be asked now.
    param($S, $Detail, [switch]$Silent)
    if (-not (Test-AstroPauseFits $S)) {
        $more = if ($Detail) { " ($Detail)" } else { '' }
        if ($Silent) {
            throw (New-AstroException 'StillRunning' ("Azure was still working on stage '$($S.Stage.Id)' when it last answered; " +
                "since then it could not be asked$more. Start a new job with the same run id to keep waiting"))
        }
        throw (New-AstroException 'StillRunning' ("Azure is still working on stage '$($S.Stage.Id)'$more. " +
            'Nothing is wrong: start a new job with the same run id to keep waiting'))
    }
    Wait-AstroInterval $S.Ctx (Get-AstroPollSeconds $S)
}

function Wait-AstroWhileBusy {
    # Wait until the current stage's Busy block stops saying "mid-change".
    # Returns at once when the stage has no Busy block.
    param($S)
    $memory = New-AstroBusyMemory
    while ($true) {
        $busy = Read-AstroBusy $S $memory
        if ($busy.Answer -eq $false -or -not $memory.SaidRunning) { return }
        Wait-AstroPause $S $busy.Trouble -Silent:($null -eq $busy.Answer)
    }
}

function Add-AstroUnreadNote {
    # Leave the stage "in-progress", saying that Azure could not tell how it went.
    param($S, [hashtable]$Record, [string]$Url, $Detail)
    $more = if ($Detail) { ": $Detail" } else { '' }
    if (Test-AstroJobUrl $Url) {
        # A child job's name is saved BEFORE the job is created, so a saved name
        # alone does not prove the job exists. Either way it is never created a
        # second time by itself.
        return Add-AstroLedgerNote $S $Record "a child job was asked for (its name is saved) but Azure could not say how it went$more"
    }
    return Add-AstroLedgerNote $S $Record "Azure accepted the request (its operation URL is saved) but could not be asked how it went$more"
}

function Wait-AstroOperation {
    # Settle a stage that was started: wait while Azure works, then record how
    # it ended. Never starts an irreversible stage again. Returns the ledger
    # record as it stands afterwards.
    #
    #   $Url           the saved operation URL, or $null if there is none.
    #   -ActReturned   Act came back without error on THIS job (so its word
    #                  counts as evidence). Without it, an earlier job died
    #                  part way.
    #
    # Throws 'StillRunning' when Azure is still working and the stage's
    # MaxMinutes are used up; the caller ends the job "paused".
    param($S, [hashtable]$Record, $Desired, $Url, [switch]$ActReturned)
    $stage = $S.Stage
    $irreversible = Test-AstroIrreversible $stage.Reversibility

    # Act just returned and the world is already as desired: done, without
    # troubling Azure. (On a resume the caller has already looked.)
    # Not for a stage whose Act only STARTS the work (a child runbook stage):
    # its job is still running, and the next stage must not begin until the
    # job has ended. Observe is asked once the job is done.
    if ($ActReturned -and $null -ne $Desired -and -not $stage.ActOnlyStarts) {
        $current = Get-AstroObserved $S
        if ($current -ceq $Desired) { return Complete-AstroOrFail $S $Record $current }
    }

    $look = Get-AstroSettledLook $S $Url
    if ($look.What -eq 'failed') {
        # Azure's own verdict on this very request.
        $why = if ($look.Detail) { $look.Detail } else { 'Azure reported a failure' }
        return Update-AstroLedger $S.Ctx $Record fail $S.Token "operation-failed: $why"
    }
    if ($look.What -eq 'stuck') {
        # A child job that waits for a person (Suspended, say). It is neither
        # running nor finished, so the stage stays in-progress with the reason
        # saved, and nothing is started again: once a person resumes or stops
        # the job, the same run id picks it up from here.
        return Add-AstroLedgerNote $S $Record $look.Detail
    }
    # Azure says done: Observe still has the last word (a result that is not
    # the desired one marks the stage failed).
    if ($look.What -eq 'succeeded') {
        return Complete-AstroOrFail $S $Record (Get-AstroObserved $S)
    }
    if ($look.What -eq 'unread' -and -not $stage.ActOnlyStarts) {
        # The URL could not be asked, and no Busy block could stand in for it.
        # Azure may well be working on it, so an Observe that does not show the
        # change yet proves nothing: never mark it failed for that, and never
        # send it again. With nothing to check, Azure's word is the only evidence
        # there is, so it is not called done without it either.
        if ($null -ne $Desired) {
            $current = Get-AstroObserved $S
            if ($current -ceq $Desired) { return Complete-AstroOrFail $S $Record $current }
        }
        return Add-AstroUnreadNote $S $Record $Url $look.Detail
    }
    if ($ActReturned) {
        # No verdict, but Act returned without error on this job. For most
        # stages that has always counted as "it did its work", and Observe
        # decides, exactly as for a stage that saved no URL.
        # A stage whose Act only STARTS the work (a child runbook stage) is
        # different: its Act returning says nothing about how the work went.
        # So without a verdict it stays in-progress, with the reason saved,
        # and the same run id asks again next time.
        if (-not $stage.ActOnlyStarts) { return Complete-AstroOrFail $S $Record (Get-AstroObserved $S) }
        $more = if ($look.Detail) { ": $($look.Detail)" } else { '' }
        return Add-AstroLedgerNote $S $Record "the child job was started but how it is going could not be read$more"
    }

    if ($look.What -eq 'settled') {
        # An earlier job died, and the resource is not changing now. Look once
        # more: the change may have landed between the first look and this one.
        $current = Get-AstroObserved $S
        if ($null -ne $Desired -and $current -ceq $Desired) { return Complete-AstroOrFail $S $Record $current }
        if (-not $irreversible) { return Invoke-AstroAct $S $stage $S.StageContext $Record $Desired }   # reversible: try again
        # Nothing is in flight and the change is not there. It was refused,
        # rolled back or never arrived, and nothing here can tell which, so a
        # person decides whether to try again.
        return Add-AstroLedgerNote $S $Record 'the step was started, Azure is not working on it now, and the change is not there (it was refused, rolled back or never arrived)'
    }

    # Unread or unknown. A reversible step is simply tried again, unless Azure
    # has it and could not be asked: then it may still be working on it.
    if (-not $irreversible -and $look.What -ne 'unread') { return Invoke-AstroAct $S $stage $S.StageContext $Record $Desired }
    if ($Url) { return Add-AstroUnreadNote $S $Record $Url $look.Detail }
    if ($Record.last_error) { return $Record }   # keep the original reason
    return Add-AstroLedgerNote $S $Record 'the step was started but there is no record that it finished (the job probably stopped mid-step)'
}

function Invoke-AstroOperation {
    # Run (or resume) one stage under the "never repeat an irreversible step"
    # rules. Returns the ledger record as it stands afterwards.
    param($S, $Stage, $StageContext, [hashtable]$Record, $Desired)
    $irreversible = Test-AstroIrreversible $Stage.Reversibility
    # A lost version race means another writer moved the record: re-read it
    # and decide again from its new state. Three tries at most.
    for ($attempt = 0; $attempt -lt 3; $attempt++) {
        $stored = Get-AstroLedgerRecord $S.Ctx $Record.runbook_id $Record.run_id $Record.stage $Record.resource_id
        if ($null -eq $stored) { $stored = $Record }
        try {
            if ($stored.state -in 'completed', 'failed') { return $stored }

            if ($stored.state -eq 'in-progress') {
                # An earlier job started this stage and did not finish the
                # paperwork. Take the record over under our lease.
                $adopted = Update-AstroLedger $S.Ctx $stored resume $S.Token
                if ($null -eq $adopted) { continue }
                # A saved operation URL means Azure accepted the request but
                # Act never returned. That is not an "Act finished" marker, so
                # it must not be treated as one below.
                $saved = Get-AstroSavedOperation $adopted.lro_token
                # Look at the world first. If it is already as desired, the
                # stage is done, whatever happened to the earlier job.
                # Except for a child job still on the books: the job is
                # waited for first (Wait-AstroOperation asks Observe once it
                # has ended), so the next stage never overlaps it.
                $current = Get-AstroObserved $S
                $childJob = $Stage.ActOnlyStarts -and $saved -and (Test-AstroJobUrl $saved)
                if ($null -ne $Desired -and $current -ceq $Desired -and -not $childJob) { return Complete-AstroOrFail $S $adopted $current }
                if ($adopted.lro_token -and -not $saved) {
                    # Act did return last time. Do not run it again: just
                    # record the result.
                    $marker = [string]$adopted.lro_token
                    if ($marker.StartsWith($script:AstroSyncFailed)) {
                        return Update-AstroLedger $S.Ctx $adopted fail $S.Token "rejected: $($marker.Substring($script:AstroSyncFailed.Length))"
                    }
                    # ... once the resource has settled (see Invoke-AstroAct).
                    Wait-AstroWhileBusy $S
                    return Complete-AstroOrFail $S $adopted (Get-AstroObserved $S)
                }
                if ($saved -or $irreversible) {
                    # Started, not finished, not at the desired state. An
                    # irreversible stage is never run again. So find out what
                    # Azure is doing: ask the saved URL, or failing that the
                    # stage's Busy block, and wait while Azure works. This is
                    # what tells "Azure is still failing over" from "the
                    # request never landed".
                    # (A reversible stage with a saved URL is waited for too:
                    # starting a second copy of a change in flight helps nobody.)
                    return Wait-AstroOperation $S $adopted $Desired $saved
                }
                # A reversible stage with nothing in flight is safe to run again.
                return Invoke-AstroAct $S $Stage $StageContext $adopted $Desired
            }

            # "intended": a newer lease first takes the record over, then
            # observe, mark it in-progress, and act unless already done.
            $rebound = Update-AstroLedger $S.Ctx $stored rebind $S.Token
            if ($rebound) { $stored = $rebound }
            $current = Get-AstroObserved $S
            $stored = Update-AstroLedger $S.Ctx $stored begin $S.Token
            if ($null -ne $Desired -and $current -ceq $Desired) {
                # Already as desired: complete without acting at all.
                return Complete-AstroOrFail $S $stored $current
            }
            # Guards for an irreversible stage: what we are about to aim for
            # must be exactly what was written down as the intent.
            if ($irreversible -and $null -ne $Desired -and $null -eq $stored.expected_post_condition) {
                return Update-AstroLedger $S.Ctx $stored fail $S.Token "pre-invoke-guard: irreversible record has no recorded expected result for desired '$Desired'"
            }
            if ($irreversible -and $null -ne $stored.expected_post_condition -and $stored.expected_post_condition -cne $Desired) {
                return Update-AstroLedger $S.Ctx $stored fail $S.Token "pre-invoke-guard: desired '$Desired' != expected '$($stored.expected_post_condition)'"
            }
            return Invoke-AstroAct $S $Stage $StageContext $stored $Desired
        } catch {
            if ((Get-AstroErrorKind $_) -ne 'Replay') { throw }
        }
    }
    $latest = Get-AstroLedgerRecord $S.Ctx $Record.runbook_id $Record.run_id $Record.stage $Record.resource_id
    if ($latest) { return $latest } else { return $Record }
}

function Get-AstroUnknownOutcome {
    # Explain a stage whose outcome is not known, and what to do about it.
    param($Stage, $Record, $ErrorText)
    $reason = if ($ErrorText) { $ErrorText } elseif ($Record) { $Record.last_error } else { $null }
    $cause = if ($reason) { " ($reason)" } else { '' }
    if ($Record -and $Record.state -eq 'in-progress' -and -not $Record.lro_token -and (Test-AstroIrreversible $Stage.Reversibility)) {
        return ("irreversible step was started but its outcome is unknown$cause. It will not be run again by itself. " +
            'A person must check the resource, then use Reset-AstroStage -ConfirmIrreversible if it is safe to try again')
    }
    $savedUrl = if ($Record) { Get-AstroSavedOperation $Record.lro_token } else { $null }
    if ($Record -and $Record.state -eq 'in-progress' -and $savedUrl -and (Test-AstroJobUrl $savedUrl) -and (Test-AstroIrreversible $Stage.Reversibility)) {
        # An irreversible child runbook stage whose job could not be read (or
        # is waiting for a person). The job is never started a second time.
        return ("irreversible child job could not be settled$cause. It will not be started again. " +
            'Look at the job in the Automation account; once it has finished, run the same run id again. ' +
            'If Azure has no such job, a person must check the resource, then use Reset-AstroStage -ConfirmIrreversible if it is safe to try again')
    }
    if ($Record -and $Record.state -eq 'in-progress' -and $savedUrl -and (Test-AstroIrreversible $Stage.Reversibility)) {
        # The saved URL proves Azure accepted the request, but nothing could
        # say how it went (the URL could not be read and there is no Busy
        # block, or neither gave a clear answer). Running the same run id
        # again does no harm: the stage completes by itself once Observe
        # reports the desired state, and it is never started a second time.
        return ("irreversible step was accepted by Azure but its result could not be read$cause. It will not be started again. " +
            'Run the same run id again once Azure has finished: the stage completes if Observe reports the desired state. ' +
            'Otherwise a person must check the resource')
    }
    $state = if ($Record) { $Record.state } else { 'not started' }
    return "stage left $state; its outcome is not known yet$cause. Run the same run id again to resume it"
}

# --------------------------------------------------------------------------- #
# One stage
# --------------------------------------------------------------------------- #

# How often stretching the lease is tried before a stage, and the wait between.
$script:AstroStretchTries = 3
$script:AstroStretchPauseSeconds = 5

function Invoke-AstroStep {
    # Handle one stage. Returns $null to go on to the next stage, or
    # @{ Outcome; State; Message } to stop the job here.
    param($S, $Stage, [int]$Number, [int]$Total)
    $ctx = $S.Ctx; $run = $S.Run; $token = $S.Token
    $label = "[$Number/$Total] $($Stage.Id)"
    $existing = Get-AstroLedgerRecord $ctx $run.runbook_id $run.run_id $Stage.Id $run.resource_id
    $approval = if ($Stage.Gated) { (Get-AstroApprovals $ctx $run.runbook_id $run.run_id)[$Stage.Id] } else { $null }

    # The stage's policy must not have changed since it was first recorded.
    if ($existing -and ($existing.stage_reversibility -cne $Stage.Reversibility -or [bool]$existing.stage_gated -ne [bool]$Stage.Gated)) {
        $message = ("stage '$($Stage.Id)' policy changed since it was recorded (stored $($existing.stage_reversibility), " +
            "gated=$([bool]$existing.stage_gated); declared $($Stage.Reversibility), gated=$([bool]$Stage.Gated)); " +
            'use a new run id or restore the old declaration')
        $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-policy-drift' @{ Record = $existing; After = $message }
        return @{ Outcome = 'failed'; State = 'failed'; Message = $message + (Get-AstroAuditNote $err) }
    }

    # Already done on an earlier job: skip (and catch up its audit record).
    if ($existing -and $existing.state -eq 'completed') {
        $err = Add-AstroLateAudit $S $Stage 'stage-completed' $existing $approval
        if ($err) { return @{ Outcome = 'indeterminate'; State = 'indeterminate'; Message = (Get-AstroAuditFailed "stage $($Stage.Id) finished but its audit record could not be written" $err) } }
        & $S.Say "$label skipped (already done)"
        return $null
    }
    if ($existing -and $existing.state -eq 'failed') {
        $err = Add-AstroLateAudit $S $Stage 'stage-failed' $existing $approval
        $why = if ($existing.post_condition) { $existing.post_condition } else { 'stage failed' }
        return @{ Outcome = 'failed'; State = 'failed'; Message = $why + (Get-AstroAuditNote $err) }
    }

    # The gate. No approval on record means stop here and wait.
    if ($Stage.Gated -and -not $approval) {
        $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-waiting-for-approval'
        $note = (Get-AstroAuditNote $err).Trim('; ')
        return @{ Outcome = 'waiting-for-approval'; State = 'waiting-for-approval'; Message = $(if ($note) { $note } else { $null }) }
    }

    # The time budget. A cloud job is stopped dead at three hours, with no
    # warning we know of. So before starting a stage, check it can finish
    # inside the budget; if not, stop cleanly here and let the next job go on.
    $elapsed = ((Get-AstroNow $ctx) - $S.StartedAt).TotalMinutes
    if ($elapsed + $Stage.MaxMinutes -gt $S.BudgetMinutes) {
        $message = ("paused before stage '$($Stage.Id)': $([int]$elapsed) minutes used and the stage may take " +
            "$($Stage.MaxMinutes), which would pass this job's $($S.BudgetMinutes) minute budget. Start a new job with the same run id to continue")
        return @{ Outcome = 'paused'; State = 'running'; Message = $message }
    }

    # Stretch the lease to cover this stage's declared time. This is the
    # protection that does not depend on the background heartbeat.
    # A failed write is tried again (one that did land, with its answer lost,
    # reads as a takeover and stops the job). If it never gets through, nothing
    # may start: the stage could outlive the lease, and another job would act on
    # the resource at the same time.
    $covered = $false
    for ($try = 1; -not $covered -and $try -le $script:AstroStretchTries; $try++) {
        if ($try -gt 1) { Wait-AstroInterval $ctx $script:AstroStretchPauseSeconds }
        if (-not (Invoke-AstroBeat $ctx $S.Keeper -MinimumTtl ([timespan]::FromMinutes($Stage.MaxMinutes + 2)))) {
            return Get-AstroLeaseLostStop $S $Stage "lease '$($run.resource_id)': $($S.Keeper.Lost)"
        }
        $covered = Test-AstroLeaseCovers $ctx $S.Keeper ([timespan]::FromMinutes($Stage.MaxMinutes))
    }
    if (-not $covered) {
        $message = ("paused before stage '$($Stage.Id)': the lease could not be stretched to cover the $($Stage.MaxMinutes) minutes " +
            'the stage may take, so nothing was started. Start a new job with the same run id to continue')
        return @{ Outcome = 'paused'; State = 'running'; Message = $message }
    }

    & $S.Say "$label started"
    $started = [System.Diagnostics.Stopwatch]::StartNew()
    $S.OutputText = $null
    $result = $null
    try {
        [void](Set-AstroRun $ctx $run.runbook_id $run.run_id $token @{ state = 'running'; current_stage = $Stage.Id; last_error = $null })

        # What the stage's script blocks are told about the run.
        $stageContext = [pscustomobject]@{
            RunbookId    = $run.runbook_id
            RunId        = $run.run_id
            ResourceId   = $run.resource_id
            StageId      = $Stage.Id
            Parameters   = $run.parameters
            FencingToken = $token
            _Context     = $ctx
            _Keeper      = $S.Keeper
            # For the module's ready-made stages (New-AstroScriptStage): the
            # stage being run, and the job log, so a script's lines are shown
            # as they come.
            _Stage       = $Stage
            _Say         = $S.Say
        }
        # $stage.EnsureLease() lets a long Act re-check the lease between its
        # own side effects.
        $stageContext | Add-Member -MemberType ScriptMethod -Name EnsureLease -Value { Assert-AstroLease $this._Context $this._Keeper }

        # Remember the stage in hand so Get-AstroObserved can run its Observe block.
        $S.Stage = $Stage
        $S.StageContext = $stageContext
        # When this stage started, so a wait for Azure knows how much of the
        # stage's MaxMinutes is left.
        $S.StageStartedAt = Get-AstroNow $ctx

        Assert-AstroLeaseNotLost $ctx $S.Keeper
        $desired = Invoke-AstroBlock 'Desired' $Stage.Desired $stageContext
        $record = $existing
        $intentKey = $null
        if ($null -eq $record) {
            # First time: write the intent down before anything acts.
            $record = Add-AstroLedgerIntent $ctx $run $Stage $token (Get-AstroObserved $S) $desired
            Write-AstroAudit $ctx $run $token $Stage 'stage-intent-recorded' @{ Record = $record }
            $intentKey = Get-AstroTrailKey 'stage-intent-recorded' $record.key $Stage.Id
        } elseif ($null -ne $S.Trail -and -not $S.Trail.Contains((Get-AstroTrailKey 'stage-intent-recorded' $record.key $Stage.Id))) {
            Write-AstroAudit $ctx $run $token $Stage 'stage-intent-recorded' @{ Record = $record; After = $script:AstroLate }
            $intentKey = Get-AstroTrailKey 'stage-intent-recorded' $record.key $Stage.Id
        }
        if ($intentKey -and $null -ne $S.Trail) { [void]$S.Trail.Add($intentKey) }

        $result = Invoke-AstroOperation $S $Stage $stageContext $record $desired
    } catch {
        $kind = Get-AstroErrorKind $_
        if ($kind -in 'LeaseLost', 'Fence') {
            return Get-AstroLeaseLostStop $S $Stage $_.Exception.Message
        }
        if ($kind -eq 'StillRunning') {
            # Not an error. Azure is still working and this stage has waited
            # as long as it may. The run stays "running", the stage stays
            # "in-progress" with its handle, and the next job with the same
            # run id picks the wait up again. (The caller prints the message.)
            $message = $_.Exception.Message
            $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-still-running' @{ Approval = $approval; After = $message; OutputText = $S.OutputText }
            return @{ Outcome = 'paused'; State = 'running'; Message = $message + (Get-AstroAuditNote $err) }
        }
        # The same error can come from a look at the world: a check whose
        # interpreter has gone says so in these words. While the record is
        # "in-progress" Act has run, so it does not mean that nothing was started.
        $current = Get-AstroLedgerRecord $ctx $run.runbook_id $run.run_id $Stage.Id $run.resource_id
        if ($kind -eq 'NotStarted' -and ($null -eq $current -or $current.state -ne 'in-progress')) {
            $message = "rejected before anything started (safe to run again): $($_.Exception.Message)"
            $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-pre-issuance-failure' @{ Approval = $approval; After = $message }
            & $S.Say "$label failed: $message"
            return @{ Outcome = 'failed'; State = 'failed'; Message = $message + (Get-AstroAuditNote $err) }
        }
        $message = Get-AstroUnknownOutcome $Stage $current (Get-AstroErrorText $_)
        $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-error' @{ Record = $current; Approval = $approval; After = $message; OutputText = $S.OutputText }
        & $S.Say "$label stopped: $message"
        return @{ Outcome = 'indeterminate'; State = 'indeterminate'; Message = $message + (Get-AstroAuditNote $err) }
    }

    $took = '{0:n1}s' -f $started.Elapsed.TotalSeconds
    if ($result.state -eq 'completed') {
        $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-completed' @{ Record = $result; Approval = $approval; OutputText = $S.OutputText }
        if ($err) {
            return @{ Outcome = 'indeterminate'; State = 'indeterminate'; Message = (Get-AstroAuditFailed "stage $($Stage.Id) finished but its audit record could not be written" $err) }
        }
        if ($null -ne $S.Trail) { [void]$S.Trail.Add((Get-AstroTrailKey 'stage-completed' $result.key $Stage.Id)) }
        & $S.Say "$label completed in $took"
        return $null
    }
    if ($result.state -eq 'failed') {
        $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-failed' @{ Record = $result; Approval = $approval; OutputText = $S.OutputText }
        if (-not $err -and $null -ne $S.Trail) { [void]$S.Trail.Add((Get-AstroTrailKey 'stage-failed' $result.key $Stage.Id)) }
        $why = if ($result.post_condition) { $result.post_condition } else { 'stage failed' }
        & $S.Say "$label failed: $why"
        return @{ Outcome = 'failed'; State = 'failed'; Message = $why + (Get-AstroAuditNote $err) }
    }
    $message = Get-AstroUnknownOutcome $Stage $result $null
    $err = Write-AstroAuditSafe $ctx $run $token $Stage 'stage-indeterminate' @{ Record = $result; Approval = $approval; After = $message; OutputText = $S.OutputText }
    & $S.Say "$label stopped: $message"
    return @{ Outcome = 'indeterminate'; State = 'indeterminate'; Message = $message + (Get-AstroAuditNote $err) }
}

function Get-AstroLeaseLostStop {
    # The job no longer holds the lease: stop without touching the run record
    # (the new holder owns it now).
    param($S, $Stage, [string]$Why)
    $message = "lease lost, stopped before acting further: $Why"
    $err = Write-AstroAuditSafe $S.Ctx $S.Run $S.Token $Stage 'lease-lost' @{ After = $message }
    return @{ Outcome = 'lease-lost'; State = $null; Message = $message + (Get-AstroAuditNote $err) }
}

function Add-AstroLateAudit {
    # Write a stage's final audit record if an earlier job failed to.
    # Returns $null when the trail is complete, or why the write failed.
    param($S, $Stage, [string]$Action, [hashtable]$Record, $Approval)
    if ($null -eq $S.Trail) { return $null }
    $key = Get-AstroTrailKey $Action $Record.key $Stage.Id
    if ($S.Trail.Contains($key)) { return $null }
    $after = if ($Record.post_condition) { "$($Record.post_condition) $script:AstroLate" } else { $script:AstroLate }
    $err = Write-AstroAuditSafe $S.Ctx $S.Run $S.Token $Stage $Action @{ Record = $Record; Approval = $Approval; After = $after }
    if (-not $err) { [void]$S.Trail.Add($key) }
    return $err
}

# --------------------------------------------------------------------------- #
# One job
# --------------------------------------------------------------------------- #

function Invoke-AstroRunLocked {
    # Everything a job does while it holds the lease. Returns
    # @{ Outcome; Stage; Message }.
    param($S)
    $ctx = $S.Ctx; $run = $S.Run; $token = $S.Token; $version = $S.Version

    # --- Hold the run to the runbook code it began with ---------------------
    if ($run.runbook_version -cne $version.Fingerprint) {
        if ($run.runbook_version) {
            $repins = Get-AstroRepins $ctx $run.runbook_id $run.run_id
            $accepted = $repins | Where-Object { $_.from_version -ceq $run.runbook_version -and $_.to_version -ceq $version.Fingerprint } | Select-Object -First 1
            if (-not $accepted) {
                # Refuse, and change nothing but the audit trail, so putting
                # the old code back resumes the run.
                $message = Get-AstroVersionChange $run $version
                $err = Write-AstroAuditSafe $ctx $run $token $null 'runbook-version-changed' @{ Before = $run.runbook_version; After = $message }
                return @{ Outcome = 'runbook-changed'; Stage = $run.current_stage; Message = $message + (Get-AstroAuditNote $err); NoState = $true }
            }
            # An approver accepted this exact change. Audit first, then move
            # the pin: if the audit write fails, the pin has not moved.
            $err = Write-AstroAuditSafe $ctx $run $token $null 'runbook-repinned' @{
                Approval  = @{ approved_by = $accepted.approved_by; reference = $accepted.reason }
                Before    = $run.runbook_version
                After     = "continues on $(Format-AstroVersion $version.Fingerprint $version.Label): $($accepted.reason)"
                LedgerRef = "$($run.key)|$($accepted.key)"
            }
            if ($err) {
                return Stop-AstroRunParked $S $run.current_stage (Get-AstroAuditFailed 'the accepted runbook change could not be written to the audit trail, so nothing was done' $err)
            }
        }
        try {
            $run = Set-AstroRun $ctx $run.runbook_id $run.run_id $token @{
                runbook_version = $version.Fingerprint; runbook_label = $version.Label; runbook_sources = $version.Manifest
            }
            $S.Run = $run
        } catch {
            if ((Get-AstroErrorKind $_) -ne 'Fence') { throw }
            return @{ Outcome = 'lease-lost'; Stage = $null; Message = $_.Exception.Message; NoState = $true }
        }
    }

    # --- Mark the run as running --------------------------------------------
    try {
        $run = Set-AstroRun $ctx $run.runbook_id $run.run_id $token @{ state = 'running'; last_error = $null }
        $S.Run = $run
    } catch {
        if ((Get-AstroErrorKind $_) -ne 'Fence') { throw }
        return @{ Outcome = 'lease-lost'; Stage = $null; Message = $_.Exception.Message; NoState = $true }
    }

    # --- Read the audit trail so far, then record that this job started -----
    try {
        $rows = (Read-AstroAuditTrail $ctx $run.runbook_id $run.run_id).Rows
        $S.Trail = [System.Collections.Generic.HashSet[string]]::new()
        foreach ($row in $rows) {
            $p = $row.Payload
            [void]$S.Trail.Add((Get-AstroTrailKey ([string]$p['action']) ([string]$p['ledger_ref']) $p['stage']))
        }
    } catch {
        return Stop-AstroRunParked $S $null (Get-AstroAuditFailed 'the audit trail could not be read, so nothing was done' (Get-AstroErrorText $_))
    }
    $err = Write-AstroAuditSafe $ctx $run $token $null 'run-started'
    if (-not $err) { $err = Add-AstroLateApprovals $S }
    if ($err) {
        return Stop-AstroRunParked $S $null (Get-AstroAuditFailed 'the audit trail could not be written, so nothing was done' $err)
    }

    # --- Walk the stages ----------------------------------------------------
    $stages = @($S.Runbook.Stages)
    for ($i = 0; $i -lt $stages.Count; $i++) {
        $stop = Invoke-AstroStep $S $stages[$i] ($i + 1) $stages.Count
        if ($null -eq $stop) { continue }
        if ($stop.Outcome -eq 'waiting-for-approval') { & $S.Say "[$($i + 1)/$($stages.Count)] $($stages[$i].Id) waiting for approval" }
        if ($stop.Outcome -eq 'paused') { & $S.Say $stop.Message }
        return Complete-AstroRun $S $stages[$i] $stop
    }
    return Complete-AstroRun $S $null @{ Outcome = 'succeeded'; State = 'succeeded'; Message = $null }
}

function Add-AstroLateApprovals {
    # Write any approval or repin audit record that the approver's own write
    # failed to (or was never allowed to make).
    param($S)
    $ctx = $S.Ctx; $run = $S.Run
    foreach ($repin in (Get-AstroRepins $ctx $run.runbook_id $run.run_id)) {
        $ref = "$($run.key)|$($repin.key)"
        $key = Get-AstroTrailKey 'runbook-repin-recorded' $ref $null
        if ($S.Trail.Contains($key)) { continue }
        $err = Write-AstroAuditSafe $ctx $run $S.Token $null 'runbook-repin-recorded' @{
            Approval = @{ approved_by = $repin.approved_by; reference = $repin.reason }
            Before = $repin.from_version; After = "$($repin.to_version) $script:AstroLate"; LedgerRef = $ref
        }
        if ($err) { return $err }
        [void]$S.Trail.Add($key)
    }
    $approvals = Get-AstroApprovals $ctx $run.runbook_id $run.run_id
    foreach ($stageId in ($approvals.Keys | Sort-Object)) {
        $key = Get-AstroTrailKey 'approval-recorded' $run.key $stageId
        if ($S.Trail.Contains($key)) { continue }
        $stage = $S.Runbook.Stages | Where-Object { $_.Id -ceq $stageId } | Select-Object -First 1
        if (-not $stage) { continue }   # an approval for a stage this runbook no longer has
        $err = Write-AstroAuditSafe $ctx $run $S.Token $stage 'approval-recorded' @{ Approval = $approvals[$stageId]; After = $script:AstroLate }
        if ($err) { return $err }
        [void]$S.Trail.Add($key)
    }
    return $null
}

function Stop-AstroRunParked {
    # Stop as "indeterminate" without writing to the audit trail (it is the
    # audit trail that failed), saving why on the run record.
    param($S, $StageId, [string]$Message)
    try {
        [void](Set-AstroRun $S.Ctx $S.Run.runbook_id $S.Run.run_id $S.Token @{ state = 'indeterminate'; current_stage = $StageId; last_error = $Message })
    } catch {
        if ((Get-AstroErrorKind $_) -eq 'Fence') { return @{ Outcome = 'lease-lost'; Stage = $StageId; Message = $_.Exception.Message } }
        Write-Warning "could not save the run's state: $(Get-AstroErrorText $_)"
    }
    return @{ Outcome = 'indeterminate'; Stage = $StageId; Message = $Message }
}

function Complete-AstroRun {
    # Save how this job ended on the run record and in the audit trail.
    param($S, $Stage, [hashtable]$Stop)
    $stageId = if ($Stage) { $Stage.Id } else { $null }
    if ($Stop.State) {
        $isError = $Stop.State -in 'failed', 'indeterminate'
        try {
            [void](Set-AstroRun $S.Ctx $S.Run.runbook_id $S.Run.run_id $S.Token @{
                state = $Stop.State; current_stage = $stageId; last_error = $(if ($isError) { $Stop.Message } else { $null })
            })
        } catch {
            if ((Get-AstroErrorKind $_) -ne 'Fence') { throw }
            $Stop = @{ Outcome = 'lease-lost'; State = $null; Message = $_.Exception.Message }
        }
    }
    $err = Write-AstroAuditSafe $S.Ctx $S.Run $S.Token $Stage "run-$($Stop.Outcome)" @{ After = $Stop.Message }
    if ($err -and $Stop.State) {
        return Stop-AstroRunParked $S $stageId (Get-AstroAuditFailed "the run ended $($Stop.Outcome) but its audit record could not be written" $err)
    }
    return @{ Outcome = $Stop.Outcome; Stage = $stageId; Message = $Stop.Message }
}
