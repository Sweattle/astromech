# Astromech.Automation

A PowerShell 7 module that runs inside Azure Automation and adds the safety layer Automation lacks.

## What it adds to Azure Automation

| Automation gap | What the module does |
|---|---|
| No approval gates | A gated stage stops the job with `waiting-for-approval`. Approvals sit in their own table that the runbook's identity can only read, and every run refuses to start if its identity can write there. |
| No checkpoints in PowerShell 7 | A ledger. A new job with the same run id skips finished stages and never repeats an irreversible one. |
| Jobs stopped at 3 hours | A time budget stops the job cleanly between stages (`paused`). The next job carries on. |
| A job can die while Azure works on a slow change | The stage saves Azure's operation URL (`Save-AstroOperation`). The next job asks it, waits, and never sends the change twice. |
| No "one job at a time on this resource" | A lease row per resource, with a fencing token that shuts out a stale job. |
| Logs kept 30 days, editable | A hash-chained audit in a write-once append blob. |
| PowerShell 7 runbooks can't be signed | A version pin. A run refuses to resume on changed code until an approver accepts the change. |
| A PowerShell 7 runbook can't call a Python or PowerShell 5.1 runbook inline | `New-AstroRunbookStage` starts a runbook of any type as its own job and waits for it, keeping every guarantee above. |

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
    -Parameters @{ value = $Value } -Context (New-AstroContext -StorageAccount $StorageAccount)
```

The author writes only the stages. A full, commented copy is in [Tag-ResourceGroup.ps1](../samples/automation/tag-resource-group/Tag-ResourceGroup.ps1).

More sample runbooks are in [samples/automation](../samples/automation/README.md): hello, script stages in several languages, child runbooks of other types, and a Cosmos DB planned failover that saves Azure's operation URL so a later job can keep waiting. They match the CLI's samples.

## Stages in other languages

A stage's own blocks are PowerShell 7. To run code in another language Azure Automation supports, use one of two ready-made stages. Both keep the gate, ledger, lease, audit, pin, time budget and `paused`.

| | `New-AstroRunbookStage` | `New-AstroScriptStage` |
|---|---|---|
| Runs | A runbook in the Automation account, as its own job | A script file, as a process |
| Languages | Any runbook type: PowerShell 7.x or 5.1, Python 3, PowerShell Workflow, graphical | Python, PowerShell 7, Windows PowerShell 5.1, Bash, C# |
| Where | In Azure, or on a Hybrid Worker group (`-RunOn`) | A Hybrid Worker (or your own machine) with the interpreter. A cloud sandbox can't start processes |
| The CLI's twin | `AutomationRunbookStage` | `ScriptStage` |

```powershell
# A Python 3 runbook, started as its own job, gated and irreversible.
New-AstroRunbookStage -Id 'rotate' -Gated -Irreversible -Runbook 'Rotate-Key-Py' `
    -AutomationAccountId $accountId -MaxMinutes 60

# A Python script on the Hybrid Worker this job runs on.
New-AstroScriptStage -Id 'apply' -Gated -Irreversible -Shell python `
    -Script 'scripts/set_key.py' -Arguments 'setting' `
    -Check 'scripts/get_key.py' -Want { $args[0].Parameters['value'] }
```

**How a child runbook stage resumes.** It names the child job (a GUID) and saves the name in the ledger before it creates the job. While the job runs, Astromech reads its status. At the stage's `-MaxMinutes` this job ends `paused` and the child keeps running; the next job with the same run id waits for the same child job. A child is never started twice for the same attempt.

| The child job | What happens |
|---|---|
| `Completed` | `-Observe` (if given) has the last word |
| `Failed` or `Stopped` | The stage fails, with the job's exception |
| `Suspended`, `Blocked` or `Disconnected` | `indeterminate`: resume or stop it in the account, then run the same run id |
| Azure refused to create it | The stage fails as "safe to run again" |
| Not known whether the create landed | A reversible stage creates it under the saved name next time if Azure has none; an irreversible one waits for a person |

The managed identity needs to create and read jobs in the account (the built-in Automation Job Operator role covers both). Azure stops a child in a cloud sandbox at three hours; a child on a Hybrid Worker group has no such limit. The child's name, account, `-RunOn` and parameters are pinned; the child runbook's own code lives in the account and is not.

## How a gated run goes

Anything that can start an Automation job can drive this: an Azure DevOps or GitHub Actions pipeline, Jenkins, a webhook, a schedule or the portal. With a pipeline, for example:

1. The pipeline starts the Automation job with a run id.
2. The job runs every stage it can, then stops at the gate. Its last output line is `ASTROMECH_SUMMARY {...}` with `"outcome":"waiting-for-approval"`.
3. The pipeline waits for a person to approve (in Azure DevOps, an environment approval).
4. The pipeline calls `Approve-AstroStage` under a **separate approver identity**, with the approver's name and a link to the approval.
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
| `paused` | 6 | Time budget nearly spent, Azure is still working on a step, or the lease could not be stretched to cover the next stage; start a new job | Completed |

The codes match the Astromech CLI.

## Commands

| Command | Who uses it | What it does |
|---|---|---|
| `New-AstroContext` | everyone | Says where the state lives and how to sign in |
| `Initialize-AstroStorage` | setup | Creates the tables and the audit container |
| `New-AstroStage`, `New-AstroRunbook` | author | Declare stages and bundle them |
| `New-AstroRunbookStage` | author | Declares a stage that runs another runbook, of any type, as its own job |
| `New-AstroScriptStage` | author | Declares a stage that runs a Python, PowerShell, Bash or C# script |
| `Invoke-AstroRunbook` | author | Runs or resumes a run |
| `Stop-AstroStage` | author | Inside `Act`: say "nothing started" or "definitely refused" |
| `Save-AstroOperation` | author | Inside `Act`: saves the URL of a request Azure accepted, so a later job can ask how it went |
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
- `Interop.Tests.ps1` runs the repo's Python audit code against trails this module writes, and the reverse, and checks both tools read Automation jobs the same way.
- `ChildRunbook.Tests.ps1` runs child runbook stages against a stand-in for the Automation job API.
- `ScriptStage.Tests.ps1` runs real scripts as stages: PowerShell 7 always, and Windows PowerShell 5.1, Python and C# when installed.
- `Azurite.Tests.ps1` runs against the Azurite emulator and is skipped when it isn't running.
- `Examples.Tests.ps1` runs every sample in `samples/automation` in memory, with stand-ins for the Az commands.

## Built for the Automation sandbox

| Sandbox behavior | How the module handles it |
|---|---|
| A background heartbeat may not run | The lease is stretched to cover each stage's `-MaxMinutes` before the stage starts, so the heartbeat is a bonus. If the lease can't be stretched, the job ends `paused` and starts nothing. |
| A job may not be able to read its own runbook file | The stage script blocks are hashed from memory for the pin. The file is hashed too when it can be read. |
| No warning before the 3-hour stop | The job stops between stages at 2h45m. |

## Slow Azure changes

A stage that starts a slow Azure change (a failover) should not wait inside `-Act`. It sends the request, calls `Save-AstroOperation -Url` with the `Azure-AsyncOperation` header of the 202 answer, and returns. Astromech then asks that URL until Azure finishes. If the job dies or runs out of time, the next job with the same run id reads the saved URL and waits on. The request is never sent twice.

Give the stage a `-Busy` block as well (for Cosmos: "provisioningState is not Succeeded"). It covers a job that died before the URL was saved.

One case still ends `indeterminate`: nothing is in flight and the change is not there. The request was refused or never arrived, and nothing can tell which, so a person decides. The [cosmos-failover sample](../samples/automation/cosmos-failover/Cosmos-Failover.ps1) shows all of this.
