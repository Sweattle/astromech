# Astromech.Automation

A PowerShell 7 module that runs inside Azure Automation and adds the safety layer Automation lacks.

**Status:** built and tested locally: in memory, against the Azurite emulator, and against the Python CLI's own code. It has not yet run in a real Automation account. See "What is not proven yet".

## What it adds to Azure Automation

| Automation gap | What the module does |
|---|---|
| No approval gates | A gated stage stops the job with `waiting-for-approval`. Approvals sit in their own table that the runbook's identity can only read. |
| No checkpoints in PowerShell 7 | A ledger. A new job with the same run id skips finished stages and never repeats an irreversible one. |
| Jobs stopped at 3 hours | A time budget stops the job cleanly between stages (`paused`). The next job carries on. |
| A job can die while Azure works on a slow change | The stage saves Azure's operation URL (`Save-AstroOperation`). The next job asks it, waits, and never sends the change twice. |
| No "one job at a time on this resource" | A lease row per resource, with a fencing token that shuts out a stale job. |
| Logs kept 30 days, editable | A hash-chained audit in a write-once append blob. |
| PowerShell 7 runbooks can't be signed | A version pin. A run refuses to resume on changed code until an approver accepts the change. |

## A runbook

```powershell
param([string]$RunId, [string]$ResourceId, [string]$Value, [string]$StorageAccount)

Import-Module Astromech.Automation
Connect-AzAccount -Identity | Out-Null

$runbook = New-AstroRunbook -Name 'tag-group' -Stages @(
    New-AstroStage -Id 'show' -ReadOnly -Act { Get-AzResourceGroup -Id $ResourceId }
    New-AstroStage -Id 'tag' -Gated -Irreversible `
        -Observe { [string](Get-AzTag -ResourceId $ResourceId).Properties.TagsProperty['env'] } `
        -Desired { $Value } `
        -Act     { Update-AzTag -ResourceId $ResourceId -Tag @{ env = $Value } -Operation Merge | Out-Null }
)

Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Inputs @{ value = $Value } -Context (New-AstroContext -StorageAccount $StorageAccount)
```

The author writes only the stages. A full, commented copy is in [Tag-ResourceGroup.ps1](../examples/automation/tag-resource-group/Tag-ResourceGroup.ps1).

More sample runbooks are in [examples/automation](../examples/automation/README.md): hello, script stages, and a Cosmos DB planned failover that saves Azure's operation URL so a later job can keep waiting. They match the CLI's samples.

## How a gated run goes

1. The Azure DevOps pipeline starts the Automation job with a run id.
2. The job runs every stage it can, then stops at the gate. Its last output line is `ASTROMECH_SUMMARY {...}` with `"outcome":"waiting-for-approval"`.
3. The pipeline waits on an ADO environment approval.
4. The pipeline calls `Approve-AstroStage` under a **separate approver identity**, with the approver's name and a link to the ADO approval.
5. The pipeline starts a new job with the **same run id**. Finished stages are skipped and the gated stage runs.

## Outcomes

| Outcome | Code | Meaning | Job ends |
|---|---|---|---|
| `succeeded` | 0 | All stages done | Completed |
| `failed` | 1 | A stage failed | Failed |
| `waiting-for-approval` | 2 | Stopped at a gate | Completed |
| `indeterminate` | 3 | A person must look before anything more runs | Failed |
| `lease-lost` | 3 | This job lost the lease and stopped | Failed |
| `busy` | 4 | Another job holds the lease; nothing was done | Completed |
| `runbook-changed` | 5 | The code is not what the run began with | Failed |
| `paused` | 6 | Time budget nearly spent, or Azure is still working on a step; start a new job | Completed |

The codes match the Astromech CLI.

## Commands

| Command | Who uses it | What it does |
|---|---|---|
| `New-AstroContext` | everyone | Says where the state lives and how to sign in |
| `Initialize-AstroStorage` | setup | Creates the tables and the audit container |
| `New-AstroStage`, `New-AstroRunbook` | author | Declare stages and bundle them |
| `Invoke-AstroRunbook` | author | Runs or resumes a run |
| `Stop-AstroStage` | author | Inside `Act`: say "nothing started" or "definitely refused" |
| `Approve-AstroStage` | approver | Records an approval for a gated stage |
| `Approve-AstroRepin` | approver | Accepts changed runbook code for one run |
| `Reset-AstroStage` | operator | Reopens a failed or stuck stage |
| `Get-AstroRunStatus` | operator | Shows a run across all its jobs |
| `Get-AstroAudit`, `Test-AstroAudit` | operator | Reads the audit trail and checks its hash chain |

Each has full help: `Get-Help Invoke-AstroRunbook -Full`.

## Storage

The layout is the same as the Astromech CLI (Python), so each tool can read the other's runs.

| Where | Holds | Runbook identity | Approver identity |
|---|---|---|---|
| Table `astromech` | Lease, ledger and run records | read and write | read (optional) |
| Table `astromechapprovals` | Approvals and repins | **read only** | write |
| Container `astromech-audit` | One append blob per run | write | write (optional) |

Set a time-based retention policy with protected append writes on the audit container. The module refuses to write the blob audit to a container without one, unless you pass `-AllowMutableAudit` (for an emulator or a trial).

Sign-in uses the Automation managed identity through its identity endpoint. That endpoint only exists inside Azure, so the module cannot pick up a person's own Azure sign-in on a laptop. A connection string is accepted for local addresses only.

## Tests

```powershell
Invoke-Pester -Path automation/tests
```

- `Astromech.Automation.Tests.ps1` runs in memory. No Azure, no emulator.
- `Interop.Tests.ps1` runs the repo's Python audit code against trails this module writes, and the reverse.
- `Azurite.Tests.ps1` runs against the Azurite emulator and is skipped when it isn't running.
- `Examples.Tests.ps1` runs every sample in `examples/automation` in memory, with stand-ins for the Az commands.

## What is not proven yet

Nothing here has run in a real Automation account. Until the spike, each open question is built the safe way:

| Open question | What is built |
|---|---|
| Does a background heartbeat run in the sandbox? | It is tried. The lease is also stretched to cover each stage's `-MaxMinutes` before the stage starts, so the heartbeat is a bonus. |
| Does Table and Blob REST work with the managed identity token? | The REST calls are proven on Azurite with its account key. Signing in with the identity token is not proven. |
| Can a job read its own runbook file for the pin? | Not needed. The stage script blocks are hashed from memory. The file is hashed too when it can be read. |
| Is there a warning before the 3-hour stop? | None assumed. The job stops between stages at 2h45m. |
| Webhook JSON in PowerShell 7 | Not used. |

## Slow Azure changes

A stage that starts a slow Azure change (a failover) should not wait inside `-Act`. It sends the request, calls `Save-AstroOperation -Url` with the `Azure-AsyncOperation` header of the 202 answer, and returns. Astromech then asks that URL until Azure finishes. If the job dies or runs out of time, the next job with the same run id reads the saved URL and waits on. The request is never sent twice.

Give the stage a `-Busy` block as well (for Cosmos: "provisioningState is not Succeeded"). It covers a job that died before the URL was saved.

One case still ends `indeterminate`: nothing is in flight and the change is not there. The request was refused or never arrived, and nothing can tell which, so a person decides. The [cosmos-failover sample](../examples/automation/cosmos-failover/Cosmos-Failover.ps1) shows all of this.

Not proven: reading the operation URL with the managed identity has only run against a stand-in.
