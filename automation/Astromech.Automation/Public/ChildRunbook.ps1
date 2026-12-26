# ChildRunbook.ps1 - a stage that runs another runbook, of any type, as its
# own Automation job, and waits for it.
#
# Why: a stage written as a PowerShell script block can only run PowerShell.
# Azure Automation also runs Python 3 runbooks, PowerShell 5.1 runbooks,
# PowerShell Workflow and graphical runbooks, but a PowerShell 7 runbook
# cannot call those inline. What every runbook type CAN be is started as a
# separate job, with the Job - Create REST call. That call lets the caller
# choose the job's name, and that is what makes the stage resumable:
#
#   1. Act picks a new job name (a GUID) and saves the job's URL in the
#      ledger BEFORE asking Azure to create it (Save-AstroOperation).
#   2. Act creates the job (PUT) and returns straight away.
#   3. The runner waits for the job the same way it waits for any Azure
#      operation: it reads the job's status until it ends, or until the
#      stage's MaxMinutes are used up, when this job ends "paused" and the
#      child job carries on. The next job with the same run id finds the
#      saved name and waits again, so the parent's own three-hour limit never
#      cuts the wait short. (The child has its own limits: Azure stops a cloud
#      sandbox job at three hours, which fails the stage as "Stopped". A child
#      on a Hybrid Worker group has no such limit.)
#   4. When the child job has Completed, Observe (if given) has the last
#      word, as for every stage. Failed or Stopped fails the stage.
#
# Nothing here ever creates a second job for the same attempt: the saved name
# is reused. Only Reset-AstroStage (a person's decision) clears it.

# The Automation REST API version used for jobs. It is the current version in
# the Job - Create reference.
$script:AstroJobApiVersion = '2024-10-23'

function New-AstroRunbookStage {
    <#
    .SYNOPSIS
    Declare a stage that starts another runbook as a separate Automation job
    and waits for it to end.

    .DESCRIPTION
    The child can be any runbook type Azure Automation runs: PowerShell 7.x
    or 5.1, Python 3, PowerShell Workflow or graphical. It runs in Azure, or
    on a Hybrid Runbook Worker group when -RunOn names one.

    The stage keeps every Astromech guarantee: it is gated, pinned, audited
    and leased like any stage, and the child job is started at most once per
    attempt. If this job runs out of time, or dies, while the child job is
    still going, the next job with the same run id reconnects to the same
    child job by its saved name instead of starting another.

    How the stage ends:
      child job Completed         -> Observe/Desired decide (completed if
                                     there is no Observe)
      child job Failed or Stopped -> the stage fails
      child job Suspended, Blocked or Disconnected
                                  -> the run stops for a person: resume or
                                     stop the job, then run the same run id
      still running at MaxMinutes -> this job ends "paused"; run again
                                     (the child is not stopped)

    A child that runs in a cloud sandbox is stopped by Azure at three hours,
    which fails the stage. Run a longer child on a Hybrid Worker group
    (-RunOn): Hybrid Workers have no three-hour limit.

    WHAT THE IDENTITY NEEDS
    The identity that runs Astromech must be able to create and read jobs in
    the Automation account that holds the child runbook (the built-in
    Automation Job Operator role covers both).

    WHAT IS PINNED
    The child runbook's name, the account, -RunOn and the parameters (the text
    of any script block among them) are part of the runbook fingerprint. The
    child runbook's own code lives in the Automation account and is not:
    publish a new version of it deliberately.

    .PARAMETER Runbook
    The child runbook's name in the Automation account.

    .PARAMETER AutomationAccountId
    The Automation account's Azure resource id:
    /subscriptions/<id>/resourceGroups/<group>/providers/Microsoft.Automation/automationAccounts/<name>
    Defaults to the ASTROMECH_AUTOMATION_ACCOUNT_ID environment variable.

    .PARAMETER Parameters
    The child runbook's parameters. Each value is a string (or a number or
    $true/$false, sent as text), or a script block given the stage context,
    whose result is sent as text: { $args[0].Parameters['region'] }.

    .PARAMETER RunOn
    A Hybrid Runbook Worker group to run the child job on. Leave it out to
    run it in Azure.

    .PARAMETER MaxMinutes
    How long this job waits for the child job before it ends "paused". The
    child job is not stopped: the next job waits again.

    .PARAMETER ResourceManagerHost
    Azure Resource Manager's host name. Change it only for a sovereign cloud.

    .EXAMPLE
    # A Python 3 runbook that rotates a key, gated and irreversible.
    New-AstroRunbookStage -Id 'rotate' -Gated -Irreversible -Runbook 'Rotate-Key-Py' `
        -AutomationAccountId $accountId `
        -Parameters @{ vault = { $args[0].Parameters['vault'] } } `
        -Observe { (Get-AzKeyVaultKey -VaultName $vault -Name app).Version } `
        -Desired { $args[0].Parameters['expected_version'] }
    #>
    [CmdletBinding(DefaultParameterSetName = 'Reversible')]
    param(
        [Parameter(Mandatory)][string]$Id,
        [Parameter(Mandatory)][string]$Runbook,
        [string]$AutomationAccountId = $env:ASTROMECH_AUTOMATION_ACCOUNT_ID,
        [hashtable]$Parameters = @{},
        [string]$RunOn,
        [scriptblock]$Observe,
        $Desired,
        [switch]$Gated,
        [Parameter(ParameterSetName = 'ReadOnly')][switch]$ReadOnly,
        [Parameter(ParameterSetName = 'Irreversible')][switch]$Irreversible,
        [Parameter(ParameterSetName = 'Explicit')]
        [ValidateSet('reversible', 'read-only', 'soft-gate', 'irreversible', 'point-of-no-return')][string]$Reversibility,
        [ValidateRange(1, 170)][int]$MaxMinutes = 60,
        [ValidateSet('management.azure.com', 'management.usgovcloudapi.net', 'management.chinacloudapi.cn')]
        [string]$ResourceManagerHost = 'management.azure.com'
    )
    # Check everything now, while the runbook's author can see the mistake,
    # not in the middle of a run.
    if (-not $AutomationAccountId) {
        throw "stage '$Id': say which Automation account holds '$Runbook': pass -AutomationAccountId, or set ASTROMECH_AUTOMATION_ACCOUNT_ID"
    }
    $account = $AutomationAccountId.Trim().TrimEnd('/')
    if ($account -notmatch '(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Automation/automationAccounts/[^/]+$') {
        throw "stage '$Id': -AutomationAccountId must be an Automation account's resource id (/subscriptions/.../providers/Microsoft.Automation/automationAccounts/<name>): '$AutomationAccountId'"
    }
    # Automation's own rule for runbook names: a letter first, then letters,
    # digits, '-' and '_', at most 63 characters.
    if ($Runbook -notmatch '^[A-Za-z][A-Za-z0-9_-]{0,62}$') {
        throw "stage '$Id': not a runbook name: '$Runbook'"
    }
    if ($RunOn -and $RunOn -notmatch '^[^/\\?#]{1,128}$') { throw "stage '$Id': not a Hybrid Worker group name: '$RunOn'" }
    foreach ($name in $Parameters.Keys) {
        $value = $Parameters[$name]
        if ($null -eq $value -or ($value -isnot [scriptblock] -and $value -isnot [string] -and $value -isnot [ValueType])) {
            throw "stage '$Id': parameter '$name' must be text, a number, `$true/`$false or a script block"
        }
    }

    # Build an ordinary stage, then give it its built-in Act. The policy
    # switches are passed on exactly as given.
    $common = @{ Id = $Id; Act = $script:AstroChildAct; Gated = $Gated; MaxMinutes = $MaxMinutes }
    if ($Observe) { $common.Observe = $Observe }
    if ($PSBoundParameters.ContainsKey('Desired')) { $common.Desired = $Desired }
    if ($ReadOnly) { $common.ReadOnly = $true }
    if ($Irreversible) { $common.Irreversible = $true }
    if ($Reversibility) { $common.Reversibility = $Reversibility }
    $stage = New-AstroStage @common

    # What the stage was told. Spec is the same facts as text with sorted
    # keys: it goes into the runbook fingerprint (see Get-AstroRunbookVersion).
    $params = [ordered]@{}
    $specParams = @{}
    foreach ($name in @($Parameters.Keys | Sort-Object)) {
        $params[[string]$name] = $Parameters[$name]
        $specParams[[string]$name] = if ($Parameters[$name] -is [scriptblock]) { "{$($Parameters[$name])}" } else { [string]$Parameters[$name] }
    }
    $child = [pscustomobject]@{
        Runbook  = $Runbook
        Account  = $account
        RunOn    = $RunOn
        Params   = $params
        ArmHost  = $ResourceManagerHost
    }
    $spec = ConvertTo-AstroJson @{
        kind = 'automation-runbook'; runbook = $Runbook; account = $account.ToLowerInvariant()
        run_on = $RunOn; parameters = $specParams; host = $ResourceManagerHost
    } -Compact
    $stage | Add-Member -NotePropertyName Child -NotePropertyValue $child
    $stage | Add-Member -NotePropertyName Spec -NotePropertyValue $spec
    # Tells the runner that Act returning only means "the job was created":
    # the stage is settled by the job's own status (Wait-AstroOperation).
    $stage | Add-Member -NotePropertyName ActOnlyStarts -NotePropertyValue $true
    return $stage
}

# The Act block every child runbook stage shares. It is module code, so it can
# reach the module's private helpers; the stage's own facts come from the
# stage the runner is working on.
$script:AstroChildAct = { param($StageContext) Start-AstroChildJob $StageContext }

function Start-AstroChildJob {
    # Create the stage's child job, or reconnect to the one already asked for.
    # Runs inside Act, under the lease, with the ledger record "in-progress".
    param($StageContext)
    $active = $script:AstroActive
    if ($null -eq $active -or $null -eq $active.S.Stage.Child) { throw 'a child runbook stage can only be run by Invoke-AstroRunbook' }
    $S = $active.S
    $child = $S.Stage.Child
    $ctx = $S.Ctx

    # 1. Which job? A reversible stage that is tried again (the earlier job
    #    could not be read) finds the job name already on its ledger record:
    #    use that one, never a second.
    $stored = Get-AstroLedgerRecord $ctx $active.Record.runbook_id $active.Record.run_id $active.Record.stage $active.Record.resource_id
    $url = if ($stored) { Get-AstroSavedOperation $stored.lro_token } else { $null }
    if ($url -and -not (Test-AstroJobUrl $url)) { $url = $null }
    $fresh = -not $url
    if ($fresh) {
        # A new name, saved BEFORE the job exists. If this job dies between
        # the save and the create, the next job finds the name, asks Azure
        # about it, and learns whether the create landed.
        $url = "https://$($child.ArmHost)$($child.Account)/jobs/$([guid]::NewGuid().ToString())?api-version=$script:AstroJobApiVersion"
        Save-AstroOperation -Url $url
    }
    $name = ([uri]$url).Segments[-1]

    # 2. Reconnecting: if the job exists, there is nothing to start.
    if (-not $fresh) {
        $StageContext.EnsureLease()
        $look = Send-AstroArmRequest $ctx 'GET' $url
        if ($look.StatusCode -eq 200) { return "child job $name of runbook '$($child.Runbook)' is already there; waiting for it" }
        if ($look.StatusCode -notin 404, 410) {
            throw "could not read child job $name (HTTP $($look.StatusCode)); it was not created again"
        }
    }

    # 3. Create it. Parameters given as script blocks are worked out now,
    #    from the run's own parameters. Every value goes as text.
    $values = [ordered]@{}
    foreach ($key in $child.Params.Keys) {
        $value = $child.Params[$key]
        try { $values[$key] = Invoke-AstroBlock 'it' $value $StageContext }
        catch {
            # No job has been asked for yet, so this one is safe to run again.
            # An error with a kind (Stop-AstroStage -Rejected, a lost lease) says
            # itself what it means.
            if ((Get-AstroErrorKind $_) -notin '', 'LeaseCheck') { throw }
            Stop-AstroStage -NotStarted "parameter '$key' could not be worked out: $(Get-AstroErrorText $_)"
        }
    }
    $body = ConvertTo-AstroJson @{
        properties = @{
            runbook    = @{ name = $child.Runbook }
            parameters = $values
            runOn      = $(if ($child.RunOn) { $child.RunOn } else { '' })
        }
    } -Compact -Unicode
    # The "still mine?" check right before the side effect. If it could not be
    # made, no job has been asked for: safe to run again.
    try { Assert-AstroLease $ctx $S.Keeper }
    catch {
        if ((Get-AstroErrorKind $_) -ne 'LeaseCheck') { throw }
        Stop-AstroStage -NotStarted $_.Exception.Message
    }
    $answer = Send-AstroArmRequest $ctx 'PUT' $url $body
    $where = if ($child.RunOn) { "on Hybrid Worker group '$($child.RunOn)'" } else { 'in Azure' }
    if ($answer.StatusCode -in 200, 201) {
        return "started child job $name of runbook '$($child.Runbook)' $where"
    }
    $reason = Get-AstroArmErrorText $answer.Content
    if ($answer.StatusCode -in 400, 401, 403, 404) {
        # Azure refused the create (no such runbook, a bad parameter, no
        # permission): no job exists, so the stage is safe to try again once
        # the cause is fixed.
        Stop-AstroStage -NotStarted "Azure refused to create the child job for runbook '$($child.Runbook)' (HTTP $($answer.StatusCode))$reason"
    }
    # Anything else (a conflict, a server error) leaves it unknown whether the
    # job exists. The name stays saved, so the next job asks Azure.
    throw "creating child job $name got HTTP $($answer.StatusCode)$reason; whether it exists is not known yet"
}

function Get-AstroArmErrorText {
    # ": <code>: <message>" from a Resource Manager error body, or ''.
    param($Content)
    try { $parsed = ([string]$Content) | ConvertFrom-Json -AsHashtable -ErrorAction Stop } catch { return '' }
    if ($parsed -isnot [System.Collections.IDictionary]) { return '' }
    $err = $null
    foreach ($name in @($parsed.Keys)) { if ("$name" -ieq 'error') { $err = $parsed[$name] } }
    if ($err -isnot [System.Collections.IDictionary]) { return '' }
    $parts = @()
    foreach ($want in 'code', 'message') {
        foreach ($name in @($err.Keys)) { if ("$name" -ieq $want -and $err[$name]) { $parts += [string]$err[$name] } }
    }
    $text = $parts -join ': '
    if ($text.Length -gt 300) { $text = $text.Substring(0, 300) + ' ...[cut]' }
    if ($text) { return ": $text" } else { return '' }
}
