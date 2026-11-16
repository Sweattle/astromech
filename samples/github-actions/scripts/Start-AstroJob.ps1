# Start-AstroJob.ps1 - start an Azure Automation runbook job from a CI step,
# wait for it, read what Astromech said, and turn that into step outputs.
#
# Run it after azure/login (with enable-AzPSSession) inside azure/powershell,
# signed in as an identity with "Automation Job Operator" on the account.
#
# Two kinds of job:
#   -Kind Run       an Astromech.Automation runbook. Reads the last
#                   "ASTROMECH_SUMMARY {json}" line and its exit_code. On 6
#                   (paused) it starts a new job with the same run id, up to
#                   -PauseRetries tries in all.
#   -Kind Approval  the approver runbook (samples/automation/approve-stage).
#                   Reads its "ASTROMECH_APPROVAL {json}" line.
#
# Step outputs ($env:GITHUB_OUTPUT): outcome, exitCode, stage, runbookId, jobId.
# The step ends green on 0, and on 2 (waiting for approval) with -GateOk.
# Every other code fails it.

param(
    [Parameter(Mandatory)][string]$ResourceGroup,
    [Parameter(Mandatory)][string]$AutomationAccount,
    # The Automation runbook's name, as it is listed in the account.
    [Parameter(Mandatory)][string]$Runbook,
    # The runbook's parameters as a JSON object, for example
    # '{"RunId":"123","StorageAccount":"st1","Value":"on"}'.
    [Parameter(Mandatory)][string]$ParametersJson,
    [ValidateSet('Run', 'Approval')][string]$Kind = 'Run',
    # Exit 2 (waiting for approval) is the expected end of this step.
    [switch]$GateOk,
    [int]$PauseRetries = 3,
    [int]$PollSeconds = 30
)

$ErrorActionPreference = 'Stop'
$marker = if ($Kind -eq 'Run') { 'ASTROMECH_SUMMARY ' } else { 'ASTROMECH_APPROVAL ' }
$parameters = $ParametersJson | ConvertFrom-Json -AsHashtable

# Write one name=value pair for later steps and jobs.
function Set-StepOutput([string]$Name, [string]$Value) {
    if ($env:GITHUB_OUTPUT) { Add-Content -LiteralPath $env:GITHUB_OUTPUT -Value "$Name=$Value" }
}

# Start one job, wait for it to end, and return its status and Output lines.
function Invoke-OneJob {
    $job = Start-AzAutomationRunbook -ResourceGroupName $ResourceGroup `
        -AutomationAccountName $AutomationAccount -Name $Runbook -Parameters $parameters
    Write-Host "Started job $($job.JobId) of runbook $Runbook."

    # Automation keeps a job "New", "Activating" or "Running" while it works.
    # These are the states it ends in.
    $done = 'Completed', 'Failed', 'Stopped', 'Suspended'
    do {
        Start-Sleep -Seconds $PollSeconds
        $job = Get-AzAutomationJob -ResourceGroupName $ResourceGroup `
            -AutomationAccountName $AutomationAccount -Id $job.JobId
    } while ($job.Status -notin $done)

    # Read every Output record in full. The stream listing only holds a
    # shortened summary of each line; the record holds the whole text.
    $lines = foreach ($stream in Get-AzAutomationJobOutput -ResourceGroupName $ResourceGroup `
            -AutomationAccountName $AutomationAccount -Id $job.JobId -Stream Any) {
        $record = Get-AzAutomationJobOutputRecord -ResourceGroupName $ResourceGroup `
            -AutomationAccountName $AutomationAccount -JobId $job.JobId -Id $stream.StreamRecordId
        $value = $record.Value
        $text = if ($value -is [System.Collections.IDictionary]) {
            # Output lines keep their text under "value"; errors under "Exception".
            if ($value.Contains('value')) { $value['value'] } elseif ($value.Contains('Exception')) { $value['Exception'] } else { $value | ConvertTo-Json -Compress }
        } else { $value }
        "[$($stream.Type)] $text"
    }
    return @{ Job = $job; Lines = @($lines) }
}

$try = 1
while ($true) {
    $result = Invoke-OneJob
    # Show the job's own log in this step's log, folded.
    Write-Host "::group::Job $($result.Job.JobId) output ($($result.Job.Status))"
    $result.Lines | ForEach-Object { Write-Host $_ }
    Write-Host '::endgroup::'

    # The last line Astromech wrote is the one to read.
    $line = $result.Lines | Where-Object { $_ -like "*$marker*" } | Select-Object -Last 1
    $data = if ($line) { $line.Substring($line.IndexOf($marker) + $marker.Length) | ConvertFrom-Json } else { $null }

    if ($Kind -eq 'Approval') {
        # Recorded (or already there) only if the job completed and said so.
        $code = if ($data -and $result.Job.Status -eq 'Completed') { 0 } else { 1 }
        $outcome = if ($code -eq 0) { if ($data.created) { 'approved' } else { 'already-approved' } } else { 'failed' }
        $stage = if ($data) { $data.stage } else { '' }
        $runbookId = if ($data) { $data.runbook_id } else { '' }
        break
    }

    if (-not $data) {
        # The job ended before Astromech could say anything: a sign-in failure,
        # a missing module, a bad parameter. Treat it as failed.
        $code = 1; $outcome = 'failed'; $stage = ''; $runbookId = ''
        Write-Host "::error::Job $($result.Job.JobId) ended $($result.Job.Status) with no ASTROMECH_SUMMARY line. Its output is above."
        break
    }
    $code = [int]$data.exit_code; $outcome = $data.outcome; $stage = $data.stage; $runbookId = $data.runbook_id

    # Paused: Azure is still working, or the job's time budget ran out. A new
    # job with the same run id carries on. Anything else, or out of tries: stop.
    if ($code -ne 6 -or $try -ge $PauseRetries) { break }
    Write-Host "::notice::Run $($parameters.RunId) is paused ($($data.message)). Starting another job with the same run id ($try of $PauseRetries tries done)."
    $try++
}

Set-StepOutput 'outcome' $outcome
Set-StepOutput 'exitCode' $code
Set-StepOutput 'stage' $stage
Set-StepOutput 'runbookId' $runbookId
Set-StepOutput 'jobId' $result.Job.JobId

switch ($code) {
    0 { exit 0 }
    2 {
        if ($GateOk) { Write-Host "::notice::Run $($parameters.RunId) is waiting for approval at stage $stage."; exit 0 }
        Write-Host "::error::Run $($parameters.RunId) stopped at another gate ($stage). This workflow approves one gate; add an approve job for each further gate."
        exit 2
    }
    6 {
        Write-Host "::error::Run $($parameters.RunId) is still paused after $PauseRetries jobs. Nothing is wrong: use `"Re-run failed jobs`" to keep waiting. The run id stays the same."
        exit 6
    }
    default {
        $why = if ($data -and $data.message) { ": $($data.message)" } else { '' }
        Write-Host "::error::Run $($parameters.RunId) ended $outcome$(if ($stage) { " at stage $stage" })$why"
        exit $code
    }
}
