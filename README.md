<p align="center">
  <img src="assets/maker-plate.png" alt="Astromech maker's plate: a red triangle logo, with the name in English and in Aurebesh" width="704">
</p>

<p align="center">
  <img src="assets/banner.svg" alt="Astromech: a helper robot with two products, the Astromech CLI for Python and Astromech.Automation for Azure Automation, sharing lease, ledger, gate and audit" width="100%">
</p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-ffb648?style=flat-square&labelColor=13213a">
  <img alt="mypy strict" src="https://img.shields.io/badge/mypy-strict-7fe3c4?style=flat-square&labelColor=13213a">
  <img alt="PowerShell 7.4+" src="https://img.shields.io/badge/PowerShell-7.4%2B-7fe3c4?style=flat-square&labelColor=13213a">
  <img alt="Azure Automation" src="https://img.shields.io/badge/Azure-Automation-ffb648?style=flat-square&labelColor=13213a">
  <img alt="Azure Table Storage" src="https://img.shields.io/badge/state-Azure%20Tables-ff6b8b?style=flat-square&labelColor=13213a">
</p>

# Astromech

Astromech runs your runbooks safely. You write the steps of an operational
change, such as a failover or a config change, as an ordered list of stages.
Astromech makes sure the change runs once, on one worker, with a person's
approval where you ask for it, and leaves a tamper-evident record of what
happened.

<p align="center">
  <img src="assets/panel.webp" alt="The Astromech panel, waiting for a person's approval before the last stage of a pretend region failover" width="100%">
</p>

## Try it

You need Python 3.11 or later, and Git. You don't need a cloud account.

```bash
git clone https://github.com/Sweattle/Astromech.git
cd Astromech
python -m venv .venv
.venv/Scripts/activate        # Windows; on Linux or macOS: source .venv/bin/activate
pip install --require-hashes -r requirements.txt
pip install --no-deps -e .
astromech ui --runbook samples.cli.region_failover:runbook --resource pretend-region
```

The panel opens in your browser with a pretend region failover, which touches
nothing real. Press **Run**. It stops twice for your approval: press **Approve**
to carry on.

Next, follow the [quick start](docs/user-guide.md#2-quick-start) to do the same
from the command line, or [write a runbook](docs/user-guide.md#3-write-a-runbook)
of your own.

## Two products

| | **Astromech CLI** | **Astromech.Automation** |
| --- | --- | --- |
| Pick it if | You want to run changes from a terminal, a CI job or a deployment | Your runbooks already live in Azure Automation |
| Language | Python 3.11+ | PowerShell 7.4+ |
| Runs in | Your machine, any CI agent, or an Azure deploymentScript | An Azure Automation job |
| Stages are | Python classes; scripts in Python, PowerShell 7, Windows PowerShell 5.1, Bash or C# (`ScriptStage`); or Automation runbooks of any type, run as their own job (`AutomationRunbookStage`) | PowerShell script blocks; scripts on a Hybrid Runbook Worker in Python, PowerShell 7, Windows PowerShell 5.1, Bash or C# (`New-AstroScriptStage`); or Automation runbooks of any type (PowerShell 7.x or 5.1, Python 3, Workflow, graphical), run as their own job (`New-AstroRunbookStage`) |

In Azure, both keep their state in Table Storage in the same layout, so each can
read the other's runs. The CLI can also keep it in one local file, with no Azure
account.

## What you get

- **One worker at a time.** A fenced lease on each resource stops two runs from
  acting on it together.
- **Safe re-runs.** A ledger records each finished stage, so a crashed run
  resumes where it stopped and never repeats an irreversible step.
- **Approval gates.** A stage marked as gated waits for a person. A run
  refuses to start if its own identity could write an approval, so it can't
  approve its own gate.
- **A pinned runbook.** A run that waits at a gate for days never resumes on
  code nobody approved.
- **An audit trail you can trust.** Every step is hash-chained, and it can be
  kept in write-once Azure Blob Storage.

## Where each one runs

| Product | Where it runs | Sample |
| --- | --- | --- |
| CLI | Your own machine, in [the panel](docs/user-guide.md#the-panel) or a terminal, with no Azure account | [samples/cli/hello](samples/cli/hello/runbook.py) |
| CLI | Any CI agent: Azure DevOps, GitHub Actions, Jenkins | [Azure DevOps pipeline](samples/pipelines/azure-pipelines.yml), [GitHub Actions workflow](samples/github-actions/astromech-cli.yml) |
| CLI | An Azure deploymentScript, deployed with Bicep, ARM or Terraform | [Bicep](samples/bicep/README.md), [ARM](samples/arm/README.md), [Terraform](samples/terraform/README.md) |
| Automation | An Azure Automation job, as a PowerShell 7 runbook | [samples/automation/tag-resource-group](samples/automation/tag-resource-group/Tag-ResourceGroup.ps1) |

## How a run gets started

Astromech doesn't care what starts a run. Use whatever you already have:

- **CLI:** anything that runs a command, such as a terminal, a CI pipeline or a
  scheduler.
- **Automation:** anything that starts an Automation job, such as a pipeline, a
  webhook, a schedule or the portal.

At a gate the run stops. The caller records who approved, under an approver
identity of its own, and then starts the same run id again. The
[Azure DevOps sample](samples/pipelines/README.md) shows this with an
environment approval, and
[How a gated run goes](automation/README.md#how-a-gated-run-goes) shows it for
Automation.

## What do you want to do?

| I want to | Go to |
| --- | --- |
| Try Astromech with no cloud account | [Quick start](docs/user-guide.md#2-quick-start) |
| Run, approve and watch runbooks in my browser | [The panel](docs/user-guide.md#the-panel) |
| Run several runbooks in order | [Runbook sets](docs/user-guide.md#runbook-sets) |
| Write stages as scripts in Python, PowerShell or C# | [script_python](samples/cli/script_python/runbook.py), [script_pwsh](samples/cli/script_pwsh/runbook.py), [script_csharp](samples/cli/script_csharp/runbook.py), [automation/script-languages](samples/automation/script-languages/Script-Languages.ps1) |
| Run other Automation runbooks, of any type, as stages | [cli/child_runbook](samples/cli/child_runbook/runbook.py), [automation/child-runbook](samples/automation/child-runbook/Child-Runbook.ps1) |
| Change Azure with the Azure CLI, behind an approval gate | [script_bash_az](samples/cli/script_bash_az/runbook.py) |
| Fail over a Cosmos DB account's write region | [CLI versions](samples/cli/README.md#the-cosmos-db-failover-samples), [Automation version](samples/automation/cosmos-failover/Cosmos-Failover.ps1) |
| Add safety to my Azure Automation runbooks | [Astromech.Automation](automation/README.md) |
| See every sample | [Samples](samples/README.md) |

## A taste of the code

**CLI.** You write only the stages. The `Runner` owns the lease, the gates, the
ledger and the audit.

```python
class Apply:
    def observe(self, ctx):  return get_setting(ctx.resource_id)   # read the world
    def desired(self, ctx):  return ctx.parameters["value"]            # the state we want
    def act(self, ctx):      set_setting(ctx.resource_id, ctx.parameters["value"])

deploy = Runbook("deploy", [
    (Stage("prep"), Prep()),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True), Apply()),
])
```

```
astromech run     --runbook samples.cli.hello:runbook --run-id 42 --resource demo --parameter value=on
astromech approve --runbook samples.cli.hello:runbook --run-id 42 --stage apply --by alice --evidence CHG-7
astromech run     --runbook samples.cli.hello:runbook --run-id 42 --resource demo --parameter value=on
```

**Automation.** The same idea, in an Azure Automation runbook:

```powershell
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

## Exit codes

A pipeline acts on the exit code. Both products use the same codes.

| Code | Meaning |
| --- | --- |
| 0 | Done |
| 1 | Failed. The reason is printed and saved. A stage that is `FAILED` must be reopened before you run again |
| 2 | Waiting for approval |
| 3 | Needs a look: the outcome is unknown, or the worker stopped part way |
| 4 | Busy: another run holds the resource. Nothing was done |
| 5 | The runbook's code changed since the run began. Nothing was done |
| 6 | Paused: Azure is still working on a step, or an Automation job's time budget is nearly spent. Run the same run id again to carry on |
| 64 | Bad request: unknown runbook, run or stage, or a missing setting (CLI only) |

## Learn more

- [User guide](docs/user-guide.md): setup, writing runbooks, the panel, the command
  line, audit stores and Azure DevOps. Part 2 covers Astromech.Automation.
- [Astromech.Automation](automation/README.md): the module's commands, outcomes
  and storage.
- [Calling Astromech from any tool](docs/calling-astromech.md): the parameters,
  how the approver gets passed in, the exit codes and the logs, for any CI.
- [How the pieces fit together](docs/core-spine-components.md)
- [API reference](docs/api-reference.md)

## Develop

```
pip install --require-hashes -r requirements-dev.txt
pip install --no-deps -e .
pytest                  # or on several cores at once: pytest -n 8 --maxschedchunk=1
pytest -m "not io" -n 4 # the fast ones, to run between edits
coverage run -m pytest; coverage combine; coverage report # what CI requires: 90%
mypy
pip-audit --disable-pip -r requirements.txt -r requirements-dev.txt
Invoke-Pester -Path automation/tests
```

To type check and run the fast tests before each commit, turn on the hook once
with `git config core.hooksPath .githooks`.

Dependencies are pinned with hashes in `requirements.txt` (and
`requirements-dev.txt`), made from `pyproject.toml` with pip-compile; see the
[user guide](docs/user-guide.md#1-install) for how to change one. CI runs all of
the above on every push and pull request.

Anything the panel can do to a run, a set or a group must also work from the
command line. Put the rules where both use them (such as `sets.py` and
`groups.py`), not in the panel's folder.

The Azurite tests skip unless Azurite is running (Table on `127.0.0.1:10002`,
Blob on `127.0.0.1:10000`).
