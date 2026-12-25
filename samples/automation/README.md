# Astromech.Automation samples guide

This folder holds sample runbooks for
[Astromech.Automation](../../automation/README.md), the PowerShell 7 module
that runs inside Azure Automation. They are the same runbooks as the
[CLI samples](../cli/README.md), written the Automation way. Start with
`hello`.

| Sample | What it does | Runs in a cloud sandbox? | Needs |
| --- | --- | --- | --- |
| [hello](#hello) | Sets a value in a local JSON file | Yes | nothing extra |
| [script-stages](#script-stages) | Same as hello, with each stage a script file | **No.** Hybrid Worker or your own machine | the `scripts` folder on disk |
| [script-languages](#script-languages) | Same as hello, running the CLI samples' Python, PowerShell or C# scripts | **No.** Hybrid Worker or your own machine | the interpreter, and the scripts on disk |
| [child-runbook](#child-runbook) | Runs a Python 3 and a PowerShell 5.1 runbook, each as its own job | Yes | the two child runbooks published in the account |
| [tag-resource-group](#tag-resource-group) | Tags an Azure resource group | Yes | Az.Resources |
| [cosmos-failover](#cosmos-failover) | Moves a Cosmos DB account's write region | Yes | Az.Accounts |
| [approve-stage](approve-stage/Approve-Stage.ps1) | The approver's runbook: records who approved a gate, in its own Automation account | Yes | nothing extra |

## What is different from the CLI samples

| | CLI samples | Automation samples |
| --- | --- | --- |
| Language | Python runbook; stages in Python, PowerShell, C# or Bash | One PowerShell 7 file. A cloud sandbox has no `python`, `dotnet`, `bash` or `az` |
| Talking to Azure | The Azure CLI (`az`), signed in as a person | Az cmdlets, signed in as the Automation managed identity |
| Parameters | `--parameter name=value` | Runbook parameters |
| Approving | `astromech approve` | `Approve-AstroStage`, under a separate approver identity |
| A long wait | One stage waits up to an hour | Split into a quick "start" stage and a read-only "wait" stage, because a cloud job is stopped at 3 hours |
| Script files | Beside the runbook | Only on a Hybrid Worker. A cloud job gets the runbook file and nothing else |

**Need stages in another language?** Two ways:

- [child-runbook](#child-runbook): publish the code as a runbook of its own
  type (Python 3, PowerShell 5.1, and so on) and start it with
  `New-AstroRunbookStage`. Works in a cloud sandbox.
- [script-languages](#script-languages): run a script file with
  `New-AstroScriptStage`, on a Hybrid Runbook Worker that has the interpreter.

## How every sample runs

All four follow the same pattern.

1. **Job 1.** Start the runbook with a run id. It runs every stage it can and
   stops at the gated stage. Its last output line is `ASTROMECH_SUMMARY {...}`
   with `"outcome":"waiting-for-approval"`.
2. **Approve.** An approver runs `Approve-AstroStage` for that stage.
3. **Job 2.** Start the runbook again with the **same** run id. Finished
   stages are skipped and the run carries on from the gate.

Every sample takes these parameters:

| Parameter | Meaning |
| --- | --- |
| `RunId` | Names this piece of work. Pass the same value to every job of the run |
| `StorageAccount` | The storage account that holds Astromech's state |
| `StartedBy` | Who asked for the run. Default `automation` |
| `Context` | For tests only. Leave it out |

If a stage ends `failed`, fix the cause, reopen it with `Reset-AstroStage`,
and start a job with the same run id. Or start again with a new run id.

## Try one on your own machine

`hello` and `script-stages` need no Azure, so you can run them against
[Azurite](https://github.com/Azure/Azurite), the local storage emulator.

```powershell
# 1. Start Azurite in another window:  azurite --silent --location ./azurite-data

# 2. Let "Import-Module Astromech.Automation" find the module in this repo.
#    Run this from the repo root.
$env:PSModulePath = "$PWD/automation" + [IO.Path]::PathSeparator + $env:PSModulePath
Import-Module Astromech.Automation

# 3. Job 1: runs "prepare", then stops at the gate.
./samples/automation/hello/Hello.ps1 -RunId demo-1 -UseAzurite

# 4. Approve the gated stage.
$ctx = New-AstroContext -UseDevelopmentStorage -AllowMutableAudit
Approve-AstroStage -Context $ctx -RunbookId hello -RunId demo-1 -StageId apply -By alice -Evidence CHG-1

# 5. Job 2: the same run id carries on and finishes.
./samples/automation/hello/Hello.ps1 -RunId demo-1 -UseAzurite

# 6. Look at the run and its audit trail.
Get-AstroRunStatus -Context $ctx -RunbookId hello -RunId demo-1
Get-AstroAudit     -Context $ctx -RunbookId hello -RunId demo-1
```

`tag-resource-group` and `cosmos-failover` act on real Azure with the
managed identity, so they have no `-UseAzurite` switch. The tests in
[automation/tests/Examples.Tests.ps1](../../automation/tests/Examples.Tests.ps1)
run all four with stand-ins for Azure.

## hello

**File:** [hello/Hello.ps1](hello/Hello.ps1). CLI twin: [cli/hello](../cli/hello).

The simplest sample. It pretends to deploy a setting by writing keys into a
JSON file, so it needs no Azure resource and no Az module. Each stage has
`-Observe` (what's there now), `-Desired` (what we want) and `-Act` (make it
so).

| Parameter | Meaning | Default |
| --- | --- | --- |
| `Value` | The value the `apply` stage sets | `on` |
| `Path` | The JSON file to write | `hello-world.json` in the temp folder |
| `UseAzurite` | Keep state in Azurite on this machine | off |

**Stages**

1. `prepare` sets `prepared` to `yes`.
2. `apply` sets `setting` to `Value`. **Gated** and irreversible.
3. `verify` sets `verified` to `yes`.

In a cloud sandbox the temp folder is thrown away when a job ends, so job 2
writes a new file without `prepared` in it. That is fine for a first look.

## script-stages

**File:** [script-stages/Script-Stages.ps1](script-stages/Script-Stages.ps1),
scripts in [script-stages/scripts](script-stages/scripts). CLI twins:
[cli/script_pwsh](../cli/script_pwsh), [script_python](../cli/script_python),
[script_csharp](../cli/script_csharp).

The same job as `hello`, but each stage runs a script file: `Set-Key.ps1`
writes a key and `Get-Key.ps1` prints one (or `unset`). The scripts folder is
pinned with the runbook (`-Sources`), so a run that comes back from the gate
to an edited script is refused until an approver accepts the change.

**This sample cannot run in a cloud sandbox**, because a cloud job gets only
the runbook file. Run it on a Hybrid Runbook Worker with the folder copied to
the worker, or on your own machine with `-UseAzurite`. In a cloud sandbox, put
helper code in a module in the Runtime Environment instead.

| Parameter | Meaning | Default |
| --- | --- | --- |
| `Value` | The value the `apply` stage sets | `on` |
| `Path` | The JSON file to write | `script-demo.json` in the temp folder |
| `ScriptRoot` | The folder holding the two scripts | `scripts`, beside the runbook |
| `UseAzurite` | Keep state in Azurite on this machine | off |

**Stages**

1. `prepare` runs the set script to write `prepared = yes`.
2. `apply` runs the set script to write `setting = <Value>`. **Gated** and
   irreversible. The get script is its check: if the value is already set, the
   stage does nothing.
3. `verify` (read-only) runs the get script to print `setting`.

## tag-resource-group

**File:** [tag-resource-group/Tag-ResourceGroup.ps1](tag-resource-group/Tag-ResourceGroup.ps1).
CLI twin: [cli/script_bash_az](../cli/script_bash_az).

A first real Azure sample. It sets the `env` tag on a resource group you
already have, with `Get-AzTag` and `Update-AzTag`. Other tags are left alone.

**Needs:** Az.Resources in the Runtime Environment, and a managed identity
that can tag the group.

| Parameter | Meaning |
| --- | --- |
| `ResourceId` | The group's full id: `/subscriptions/<id>/resourceGroups/<name>` |
| `Value` | The value to set the `env` tag to |

**Stages**

1. `show` (read-only) prints the resource group.
2. `tag` sets `env=<Value>`. **Gated** and irreversible. Its check reads the
   tag, so if it's already set the stage does nothing.

## cosmos-failover

**File:** [cosmos-failover/Cosmos-Failover.ps1](cosmos-failover/Cosmos-Failover.ps1).
CLI twins: [cli/cosmos_failover_python](../cli/cosmos_failover_python),
[_pwsh](../cli/cosmos_failover_pwsh), [_bash_az](../cli/cosmos_failover_bash_az).

Moves the write region of an Azure Cosmos DB account to another region the
account already copies its data to.

This is a **planned failover**, for a drill or a move, while both regions are
up. If the current write region is down, Azure advises a *forced* failover
instead. This sample doesn't do that. The account must write in **one**
region.

**Needs:** Az.Accounts in the Runtime Environment, and a managed identity that
can read the account and fail it over (for example the DocumentDB Account
Contributor role). The stages call Azure Resource Manager with
`Invoke-AzRestMethod`, so no other Az module is needed.

| Parameter | Meaning | Default |
| --- | --- | --- |
| `ResourceId` | The account's full id, ending `/providers/Microsoft.DocumentDB/databaseAccounts/<name>` | required |
| `Region` | The region to write in afterwards. `West US` and `westus` both work | required |
| `WaitMinutes` | The longest one job waits for the failover to finish. A job that runs out ends `paused` | `120` |
| `PollSeconds` | Seconds between looks at Azure while waiting | `30` |

**Stages**

1. **`preflight`** (read-only) stops the run, before anyone is asked to
   approve, if the account writes in more than one region, is busy or
   unhealthy, or has no copy of the data in `Region`. It reports every problem
   at once.
2. **`failover`** is **gated** and **irreversible**. It reads the regions
   again, puts `Region` first and keeps the others in their old order, and
   asks Azure to start. The moment Azure accepts, it saves Azure's operation
   URL with `Save-AstroOperation` and returns. Astromech then waits for Azure,
   asking that URL every `PollSeconds`.
   - Already writing in `Region`: it starts nothing.
   - Azure is throttling (429): nothing was started, so the next job tries again.
   - Azure refuses (another 4xx): the stage is marked failed.
   - Azure is still working after `WaitMinutes`: the job ends `paused`. Start
     another job with the same run id and it waits again.
   - The job dies while Azure is working: the next job reads the saved URL
     and waits on. If the job died before the URL was saved, the stage's
     `-Busy` block (is the account "Updating"?) tells it Azure is working.
   - Nothing is in flight and the write region has not moved: the run ends
     `indeterminate` so a person can check the account.

   The failover is never sent twice in any of these cases.
3. **`verify`** (read-only) takes a fresh look and passes only if the account
   writes in `Region` and is healthy.

To fail back, start a new run (a new `RunId`) with the old region as `Region`.

## script-languages

[Script-Languages.ps1](script-languages/Script-Languages.ps1) does the same job
as hello, with each stage a script run by `New-AstroScriptStage`. It runs the
CLI samples' own script files, so a script written for the CLI runs here
unchanged.

| Parameter | Meaning |
| --- | --- |
| `Language` | `python`, `pwsh`, `powershell` (the PowerShell scripts, run by Windows PowerShell 5.1) or `csharp`. Default `python` |
| `Value` | The value `apply` sets. Default `on` |
| `Path` | The JSON file to write. Default: the job's temp folder |
| `ScriptRoot` | Where the scripts are. Default: the CLI sample's `scripts` folder in this repo |

It needs the interpreter and the scripts on disk, so it runs on a Hybrid
Runbook Worker or your own machine. A cloud sandbox can't start processes.

```powershell
./samples/automation/script-languages/Script-Languages.ps1 -RunId py-1 -Language python -UseAzurite
```

## child-runbook

[Child-Runbook.ps1](child-runbook/Child-Runbook.ps1) is a PowerShell 7.4
runbook whose stages are two other runbooks, each started as its own job with
`New-AstroRunbookStage`:

| Stage | Child runbook | Type |
| --- | --- | --- |
| `python-child` | `Astro-Child-Py` ([astro_child.py](child-runbook/children/astro_child.py)) | Python 3.10 |
| `ps51-child` (gated, irreversible) | `Astro-Child-PS51` ([Astro-Child-PS51.ps1](child-runbook/children/Astro-Child-PS51.ps1)) | PowerShell 5.1 |

To try it:

1. Publish the two children in your Automation account, with those names and
   types.
2. Give the parent's managed identity the Automation Job Operator role on the
   account, so it can create and read jobs.
3. Start the parent with `RunId`, `StorageAccount` and `AutomationAccountId`
   (the account's resource id). It runs the Python child, then stops at the
   gate.
4. Approve `ps51-child`, then start the parent again with the same run id.

`RunOn` sends both children to a Hybrid Worker group. A child still running at
its stage's `-MaxMinutes` keeps running: the parent job ends `paused`, and the
next one waits for the same child job.
