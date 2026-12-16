# Approve-Stage.ps1 - the approver's runbook: records that a person approved
# one gated stage of one run.
#
# Why a runbook of its own: Approve-AstroStage signs in with a managed
# identity, and only an identity that may write the approvals table can
# record an approval. The runbooks that do the work must not have that right,
# or a run could approve its own gate. So this runbook lives in a SEPARATE
# Automation account, whose managed identity is the only one that writes
# approvals:
#
#   Automation account     Managed identity's grants
#   main (does the work)   astromech: Contributor     astromechapprovals: Reader
#   approver (this file)   astromech: Reader          astromechapprovals: Contributor
#
# (Table roles are scoped to the one table, .../tableServices/default/tables/<name>.
# Both identities also need Storage Blob Data Contributor on the audit
# container, because both write audit records.)
#
# Who may start this runbook is the real gate. Give "Automation Job Operator"
# on the approver account only to the caller's approver identity, and make
# that identity usable only after a person approves: in GitHub, a federated
# credential that trusts only the protected environment; in Azure DevOps, an
# Approvals check on the service connection.
#
# The caller passes who approved (-By) and where that is recorded
# (-Evidence). Astromech does not decide who may approve; it records what the
# caller says, once, and audits it. Approvals are insert-only: the first one
# for a stage stands.
#
# Output: a last line that starts with ASTROMECH_APPROVAL followed by JSON,
# which the caller can read. The job ends Failed if nothing was recorded.

param(
    # The runbook whose gate this approves: the -Name given to New-AstroRunbook
    # (for example 'hello' or 'tag-group'), not the Automation runbook's name.
    [Parameter(Mandatory)][string]$RunbookId,
    # The run waiting at the gate. The same run id the caller started it with.
    [Parameter(Mandatory)][string]$RunId,
    # The gated stage, as the waiting job's summary named it ("stage").
    [Parameter(Mandatory)][string]$StageId,
    # The person who approved, as the caller's own approval record names them.
    [Parameter(Mandatory)][string]$By,
    # Where that approval is recorded: a URL or a ticket id.
    [string]$Evidence = '',
    # The storage account that holds Astromech's state.
    [string]$StorageAccount,
    # The client id of a user-assigned managed identity, if the approver
    # account uses one. Leave it out for the system-assigned identity.
    [string]$ClientId,
    # Four eyes: refuse if the only approver is who started the run. -By and
    # the run's StartedBy must name people the same way (both logins, or both
    # emails).
    [switch]$RequireDistinctApprover,
    # For tests only: a ready-made context from New-AstroContext. Leave it out.
    [object]$Context
)

Import-Module Astromech.Automation

# Sign in to the storage account as this account's managed identity: the
# approver identity, the one allowed to write approvals.
if (-not $Context) {
    $Context = if ($ClientId) { New-AstroContext -StorageAccount $StorageAccount -ClientId $ClientId }
               else { New-AstroContext -StorageAccount $StorageAccount }
}

# Record the approval. Approve-AstroStage throws on a bad stage id or an
# empty -By, which ends the job Failed so the caller sees it.
$approval = Approve-AstroStage -Context $Context -RunbookId $RunbookId -RunId $RunId `
    -StageId $StageId -By $By -Evidence $Evidence -RequireDistinctApprover:$RequireDistinctApprover

# Say what happened in plain words for the job log...
if ($approval.Created) {
    Write-Output "Stage $StageId of run $RunId approved by $($approval.ApprovedBy)."
} else {
    # A second approval changes nothing: the first one stands.
    Write-Output "Stage $StageId of run $RunId was already approved by $($approval.ApprovedBy); that approval stands."
}

# ...and as one JSON line the caller can read.
Write-Output ('ASTROMECH_APPROVAL ' + ([ordered]@{
    runbook_id  = $approval.RunbookId
    run_id      = $approval.RunId
    stage       = $approval.StageId
    approved_by = $approval.ApprovedBy
    evidence    = $approval.Evidence
    created     = $approval.Created
} | ConvertTo-Json -Compress))
