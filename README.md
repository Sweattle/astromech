<p align="center">
  <img src="assets/banner.svg" alt="Astromech: a helper robot with two products, the Astromech CLI for Python and Astromech.Automation for Azure Automation (preview), sharing lease, ledger, gate and audit" width="100%">
</p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-ffb648?style=flat-square&labelColor=13213a">
  <img alt="mypy strict" src="https://img.shields.io/badge/mypy-strict-7fe3c4?style=flat-square&labelColor=13213a">
  <img alt="PowerShell 7.4+" src="https://img.shields.io/badge/PowerShell-7.4%2B-7fe3c4?style=flat-square&labelColor=13213a">
  <img alt="Azure Automation: preview, tested on Azurite only" src="https://img.shields.io/badge/Azure%20Automation-preview%2C%20Azurite%20only-ffb648?style=flat-square&labelColor=13213a">
  <img alt="Azure Table Storage" src="https://img.shields.io/badge/state-Azure%20Tables-ff6b8b?style=flat-square&labelColor=13213a">
</p>

# Astromech

A general-purpose runbook-executor harness. You declare a runbook as an ordered
list of stages; Astromech supplies the safety machinery around them.

It comes as two products that share one storage layout, so each can read the
other's runs:

| | **Astromech CLI** | **Astromech.Automation** |
| --- | --- | --- |
| Language | Python 3.11+ | PowerShell 7.4+ |
| Runs in | An Azure DevOps pipeline, or your machine | An Azure Automation job |
| Stages are | Python classes, or scripts (`ScriptStage`) | PowerShell script blocks |
| Status | Tested locally and on Azurite; the sample pipeline has not run in a real Azure DevOps organization | **Preview.** Tested in memory and on Azurite only; it has not run in a real Automation account yet ([what is not proven](automation/README.md#what-is-not-proven-yet)) |

Both give you:

- a **fenced lease** so only one worker acts on a resource at a time,
- an **idempotent operation ledger** so a crashed worker resumes instead of
  repeating an irreversible step,
- an **audit trail**, hash-chained, that can be kept write-once in Azure Blob
  Storage,
- a **gate policy** each stage declares for itself (`gated=True` in Python,
  `-Gated` in PowerShell, means "needs approval first"),
- a **pin on the runbook's code**, so a run waiting at a gate never resumes on
  code nobody approved.

Both keep their durable state in Azure Table Storage and are meant to be
triggered from a CI/CD pipeline, for example an Azure DevOps pipeline.

**New here? Start with the [user guide](docs/user-guide.md).** Part 1 covers the
CLI: setup, a quick start on the Azurite emulator, writing runbooks and the
command line. Part 2 covers Astromech.Automation.

## Astromech CLI

The Python runner. It also has a **sealed native edge** for calling external
scripts and tools by a closed, digest-pinned catalog.

You write only the stages. The `Runner` owns the lease, its heartbeat, the
gates, the ledger and the audit:

```python
from astromech.models import Reversibility, Stage
from astromech.approvals import Approval
from astromech.runner import Runbook, Runner, StageContext


class Apply:
    def observe(self, ctx: StageContext) -> str:      # read the world
        return get_setting(ctx.resource_id)

    def desired(self, ctx: StageContext) -> str:      # the state we want
        return ctx.inputs["value"]

    def act(self, ctx: StageContext) -> None:         # make it so
        set_setting(ctx.resource_id, ctx.inputs["value"])


deploy = Runbook("deploy", [
    (Stage("prep"), Prep()),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True), Apply()),
    (Stage("cleanup"), Cleanup()),
])

runner = Runner(lock=..., ledger=..., runs=..., approvals=..., audit=...,
                audit_reader=..., clock=..., workload_identity="pipeline-sc")
result = runner.run(deploy, run_id="20261110.1", resource_id="/subscriptions/...",
                    started_by="pipeline", inputs={"value": "on"})
# result.outcome: SUCCEEDED / FAILED / WAITING_FOR_APPROVAL / INDETERMINATE / ...
# result.outcome.exit_code: 0 / 1 / 2 / 3 / 4 / 5 / 6

# After a human approves, the approving identity (not the runner's) records it:
approvals.record(deploy.definition, "20261110.1",
                 Approval("apply", approved_by="alice", reference="https://.../approval/123"))
runner.run(deploy, run_id="20261110.1", resource_id="/subscriptions/...",
           started_by="pipeline", inputs={"value": "on"})
```

`Runbook` is the only way to declare a runbook; `deploy.definition` is the
read-only view of its stages (ids, reversibility, gates).

Approvals live in a store of their own. Give the identity that runs runbooks
read-only access to it and only the approving identity write access, and a run
can never approve its own gate. Astromech records whoever the caller names
(`approve --by`) plus a pointer to the caller's own evidence (`--evidence`); the
first approval for a stage stands.

Re-running the same `run_id` is always safe: finished stages are skipped, an
in-flight one is resumed, and an irreversible step is never issued twice.

### A run keeps the code it began with

A run can wait at a gate for days. If the runbook's code is edited in between,
the resume would run code nobody approved. So a run is pinned to a fingerprint
of its runbook when it starts, and a later `run` of the same run id that finds
different code does nothing and returns `RUNBOOK_CHANGED` (exit 5). The run is
left exactly as it was, so putting the old code back resumes it.

The fingerprint covers the stage declaration, the module the `Runbook` was built
in, the module of each handler's class, and every `.py` file in those modules'
package folders. Line endings are ignored. Add anything else a handler depends
on, and give the version a readable name if you like:

```python
deploy = Runbook("deploy", [...], version="1.4.0",
                 sources=["scripts/apply.ps1", "templates"])
```

It does not cover third-party packages, Astromech itself, or files a handler
loads that you did not list in `sources`.

### A stage can be a script

If a step already exists as a script, `ScriptStage` runs it as a stage, in
Python, PowerShell 7, Bash or C# (a single `.cs` file, with the .NET 10 SDK):

```python
from astromech.scripts import ScriptStage, from_input

tag = Runbook("tag-group", [
    (Stage("show", Reversibility.READ_ONLY),
     ScriptStage("scripts/show_group.sh", shell="bash")),
    (Stage("tag", gated=True),
     ScriptStage("scripts/set_tag.sh", shell="bash",
                 check="scripts/get_tag.sh", want=from_input("value", "on"))),
])
```

- Exit code 0 means done. Any other code fails the stage, with the code and the
  end of stderr as the reason. A missing interpreter fails it as "safe to re-run";
  a script that runs past its `timeout` (default an hour) is stopped, and its
  outcome is unknown.
- The run's inputs reach the script as `ASTROMECH_INPUT_<NAME>` environment
  variables. Arguments are a fixed list; no shell is involved.
- Output streams to the log as it comes, with secret-looking strings masked. If
  the script goes quiet for `heartbeat` seconds (default 30, `None` turns it
  off), a `still running, 4m10s elapsed` line is added, so a long wait such as a
  failover doesn't look like a hung pipeline. The stage's audit record gets the
  exit code, SHA-256s of the script and its output, and the end of the output.
- `check` is a script whose last line of output is the current state, and `want`
  is the state you want. A re-run that finds it already there does nothing, and
  a script that exits 0 without getting there fails. Without a check the stage
  runs at most once.
- The scripts are pinned with the runbook, so editing one stops a waiting run
  with `RUNBOOK_CHANGED`, and each is hashed again right before it runs.
- Gates and reversibility work as for any stage: an irreversible script that
  started and never reported back is never run again. With a `busy_check`
  script the next run waits while Azure is still working (exit 6 if it runs
  out of time: run it again); otherwise it stops for a person (exit 3).

Interpreters are found on PATH; set `ASTROMECH_SHELL_PWSH`, `ASTROMECH_SHELL_BASH`
and so on to an absolute path to choose one. Samples, one per language:
[samples/cli/script_python/runbook.py](samples/cli/script_python/runbook.py),
[samples/cli/script_pwsh/runbook.py](samples/cli/script_pwsh/runbook.py),
[samples/cli/script_bash_az/runbook.py](samples/cli/script_bash_az/runbook.py) (tags a resource group
with the Azure CLI) and [samples/cli/script_csharp/runbook.py](samples/cli/script_csharp/runbook.py).

When the change is a fix you want (stage 3 had a bug, stages 1 and 2 are done),
an approver accepts it for that one run: `astromech repin --run-id 42 --by alice
--reason "fix cleanup"`. That is written to the approvals store, which the
runner identity can only read, and to the audit trail with both fingerprints.
The next `run` moves the pin and carries on. A repin accepts one change, from
the pinned code to the code `repin` was run with; a further edit needs another.
Approvals already given stay in force: accepting the change is the approver's
call.

### Run it from a pipeline

Installing the package gives you an `astromech` command (or `python -m astromech`):

```
astromech plan    --runbook samples.cli.hello:runbook
astromech run     --runbook samples.cli.hello:runbook --run-id 42 --resource demo --input value=on
astromech approve --runbook samples.cli.hello:runbook --run-id 42 --stage apply --by alice --evidence CHG-7
astromech run     --runbook samples.cli.hello:runbook --run-id 42 --resource demo --input value=on
astromech status  --runbook samples.cli.hello:runbook --run-id 42
astromech audit   --runbook samples.cli.hello:runbook --run-id 42
astromech reopen  --runbook samples.cli.hello:runbook --run-id 42 --stage apply --by alice \
                  --reason "checked the resource: nothing changed" --confirm-irreversible
astromech repin   --runbook samples.cli.hello:runbook --run-id 42 --by alice \
                  --reason "fix for the verify step"
```

The exit code says how it went, so the pipeline can act on it:

| Code | Meaning |
| --- | --- |
| 0 | done |
| 1 | failed (the reason is printed and saved) |
| 2 | waiting for approval (`--wait-ok` makes this 0) |
| 3 | needs a look: the outcome is unknown, or the worker stopped part way |
| 4 | busy: another run holds the resource, nothing was done |
| 5 | the runbook's code changed since the run began; nothing was done (see `repin`) |
| 6 | paused: Azure is still working on a step; run the same run id again to keep waiting |
| 64 | bad request: unknown runbook, run or stage, or a setting is missing |

Inside Azure DevOps the command also writes logging commands: errors and warnings
appear on the run summary, and the step sets output variables `outcome`,
`exitCode`, `stage` and `runId`. `--result-file result.json` saves the full result
as JSON; `--json` prints only that.

`run` shows progress while it goes, not only at the end. Each stage gets a line
when it starts, and again when it finishes (with how long it took), is skipped
because an earlier run did it, waits for approval, or fails. Inside Azure DevOps
each stage's output is a collapsible group, the finish line is a section, a
failure is a red error line straight away, and the step's progress shows how
many stages are done (`task.setprogress`). The run summary still gets one issue
for the run, from the end. Everything is flushed as it's written. `--json`
prints no progress.

```
##[group]Stage 3 of 4: failover
[failover] waiting for Azure to finish the failover (this can take a while)
[failover] still running, 30.0s elapsed
[failover] still running, 1m00s elapsed
[failover] cosmos-demo now writes in West US (run 1234)
##[endgroup]
##[section]Stage 3 of 4: failover done in 6m12s
##vso[task.setprogress value=75;]3 of 4 stages done
```

Every step writes to the audit trail, which by default lives in its own Azure
Table (`--audit-table`, default `astromechaudit`) next to the state table. The
audit store only ever inserts rows, and each record carries the hash of the one
before it, so `astromech audit` can show a record that was changed or removed
afterwards (exit 0 intact, 1 broken).

A Table cannot refuse an edit from someone with write access. For a trail that
storage itself refuses to change, use `--audit-store blob`: each run's trail is
one append blob in a container (`--audit-container`, default `astromech-audit`)
that has a time-based retention policy with protected append writes. New records
can be added; nothing already written can be changed or deleted, by anyone, until
the retention period ends. Astromech refuses to write to a container without such
a policy (`--audit-allow-mutable` turns that off for an emulator). Setting up the
policy is a one-time step; see
[docs/core-spine-components.md](docs/core-spine-components.md#write-once-audit-container).

`--audit-store file` writes a local JSON-lines file instead (`--audit-file`), for
trying things out. Whatever the store, keep the `auditHeadHash` that
`astromech audit` prints in the pipeline log.

If an audit write fails, the run stops with exit 3 and says so; nothing is
lost. A stage can finish just before its audit write fails, so on the next run
of the same run id the Runner checks the trail and writes any missing record
(marked "recorded late") before it goes on. Nothing is acted on twice.

Settings can be flags or `ASTROMECH_*` environment variables, so a pipeline sets
them once. The run id defaults to `BUILD_BUILDID`, so re-running a failed job
resumes the same run. The state lives in an Azure Table (`ASTROMECH_TABLE_ENDPOINT`),
reached with the agent's managed identity or, with `ASTROMECH_CREDENTIAL=azure-pipelines`,
the service connection's identity by workload identity federation (no secrets).

[samples/pipelines/azure-pipelines.yml](samples/pipelines/azure-pipelines.yml) is a sample: one
stage runs up to the gate, and a second stage waits on an environment approval,
looks up who approved, records it with `astromech approve` under a separate
approver service connection, and runs again. It has not been tried in a real
Azure DevOps organization yet. It handles one gate; a
runbook with more gates needs one approval stage per gate.

To try it locally, start [Azurite](https://github.com/Azure/Azurite) and set
`ASTROMECH_TABLE_CONNECTION_STRING` to its development connection string (with
both `TableEndpoint` and, for `--audit-store blob`, `BlobEndpoint`).

## Astromech.Automation (preview)

A PowerShell 7.4 module that runs inside an Azure Automation job and adds what
Automation lacks: approval gates, a resume ledger (PowerShell 7 runbooks have no
checkpoints), a lease per resource, a clean `paused` stop before the 3-hour job
limit, a write-once hash-chained audit, and a pin on the runbook's code.

> **Not proven in Azure yet.** The module is tested in memory, against the
> Azurite emulator, and against the CLI's own audit code. It has not run in a
> real Automation account, and signing in to Table and Blob storage with a
> managed identity token is untested. See
> [what is not proven yet](automation/README.md#what-is-not-proven-yet).

```powershell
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

Outcome codes 0 to 5 match the CLI; Automation adds `paused` (6). The
[module README](automation/README.md) has the commands, outcomes and storage
layout, [Tag-ResourceGroup.ps1](samples/automation/tag-resource-group/Tag-ResourceGroup.ps1)
is a full commented runbook, the [Automation samples guide](samples/automation/README.md)
covers the rest (hello, script stages and a Cosmos DB failover), and Part 2 of the [user guide](docs/user-guide.md)
walks through it on Azurite.

## Develop

```
pip install -e .[dev]
pytest
mypy
```

For the PowerShell module, with Pester:

```powershell
Invoke-Pester -Path automation/tests
```

The Azurite-backed tests skip unless Azurite is running, Table on
`127.0.0.1:10002` and Blob on `127.0.0.1:10000`.

Samples are in [samples](samples/README.md), one folder per product and one
folder per sample. [samples/cli/hello](samples/cli/hello/runbook.py) is a small
runbook to try the command line with, and `samples/cli/script_*` are the same
idea written as scripts. The [CLI samples guide](samples/cli/README.md) walks
through every sample, including the Cosmos DB failovers: what each one does, its
inputs, its stages and how to run it.
The same failover also runs inside an Azure deploymentScript, with standalone
[Bicep](samples/bicep/README.md), [ARM JSON](samples/arm/README.md) and
[Terraform](samples/terraform/README.md) versions and a
[pipeline](samples/pipelines/README.md) that shows its log live. The
[Automation samples guide](samples/automation/README.md) does the same for the
Astromech.Automation versions of those runbooks.

See [docs/core-spine-components.md](docs/core-spine-components.md) for how the
pieces fit together and [docs/api-reference.md](docs/api-reference.md) for the API.
