# Astromech CLI samples guide

This folder holds small runbooks you can run with the `astromech` command. Each
sample has its own folder: the runbook is `runbook.py`, and any scripts it
runs are in a `scripts` folder beside it. Each one shows a different way to
write stages. Start with `hello`, then pick the
sample in the language you use.

| Sample | What it does | Language | Needs |
| --- | --- | --- | --- |
| [hello](#hello) | Sets a value in a local JSON file | Python classes | nothing extra |
| [region_failover](region_failover/runbook.py) | Pretends to move a region, to see a longer runbook on the panel | Python classes | nothing extra |
| [script_python](#the-json-file-samples) | Same as hello, as scripts | Python scripts | nothing extra |
| [script_pwsh](#the-json-file-samples) | Same as hello, as scripts | PowerShell 7 | `pwsh` |
| [script_csharp](#the-json-file-samples) | Same as hello, as scripts | C# (single file) | .NET 10 SDK |
| [script_bash_az](#script_bash_az) | Tags an Azure resource group | Bash + Azure CLI | `bash`, `az login` |
| [child_runbook](#child_runbook) | Runs a Python 3 and a PowerShell 5.1 runbook, each as its own Azure Automation job | Automation runbooks | an Automation account with the two children published |
| [cosmos_failover_*](#the-cosmos-db-failover-samples) | Moves a Cosmos DB account's write region | Python, PowerShell or Bash, all with the Azure CLI | `az login` |
| [Cosmos failover in a deploymentScript](#the-cosmos-failover-in-an-azure-deploymentscript) | The Bash failover, run in an Azure deploymentScript from Bicep, ARM JSON or Terraform | Bash + Azure CLI, in Azure | an Azure subscription, a managed identity |

## Before you start

1. Install Astromech from the repo root: `pip install -e .`
2. Run every command below **from the repo root**, so `samples.cli.<name>` can be found.
3. Check that it works. This only lists the stages, so it needs no storage:

   ```bash
   astromech plan --runbook samples.cli.hello:runbook
   ```

4. Astromech keeps its state in Azure Table Storage. To try a real run on your
   own machine, start [Azurite](https://github.com/Azure/Azurite) (the local
   storage emulator) and point Astromech at it. These settings also keep the
   audit trail in a local file, which is fine for trying things out.

   Bash:

   ```bash
   export ASTROMECH_TABLE_CONNECTION_STRING="DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;"
   export ASTROMECH_AUDIT_STORE=file
   ```

   PowerShell:

   ```powershell
   $env:ASTROMECH_TABLE_CONNECTION_STRING = "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;"
   $env:ASTROMECH_AUDIT_STORE = "file"
   ```

   The account key above is Azurite's public, built-in development key, not a
   secret.

## The az account guard

Every sample that calls `az` refuses to run unless az is signed in to a
personal account. Before each az script, Astromech runs `az account show`
(which only reads az's local sign-in cache) and stops the stage if:

* the tenant is the Microsoft corporate tenant, or the user ends in
  `@microsoft.com`;
* the tenant is in `ASTROMECH_AZ_BLOCK_TENANTS`, or the user's domain is in
  `ASTROMECH_AZ_BLOCK_DOMAINS`;
* `ASTROMECH_AZ_ALLOW_TENANTS` is set and the tenant is not in it;
* az is not signed in, or its answer can't be read.

Lists are separated by commas. A refused stage fails as "safe to re-run", so
switch az to a personal account and run the same run id again. To check
before a run:

```powershell
python -m astromech.azguard
```

To use a personal account without signing the work one out, give az its own
folder: `$env:AZURE_CONFIG_DIR = "$HOME\.azure-personal"`, then `az login`.
The guard checks whichever folder the scripts will use. Turn the guard on in
your own runbooks with `ScriptStage(..., needs_az=True)` on every stage whose
script calls az.

## How every sample runs

All the samples follow the same pattern. Once you know it for one, you know it
for all of them.

1. **Look at the plan.** `astromech plan --runbook samples.cli.hello:runbook`
   lists the stages without running anything.
2. **Run it.** `astromech run ...` runs the stages in order. Every sample has
   one stage that needs approval, so the first run **stops there with exit
   code 2**. That is expected.
3. **Approve it.** `astromech approve --stage <stage> --by <your name>` records
   who approved. Add `--evidence <ticket or URL>` to point at your change record.
4. **Run it again** with the same `--run-id`. Finished stages are skipped, and
   the run carries on from the gate.
5. **Check it.** `astromech status` shows where the run is; `astromech audit`
   shows its audit trail.

Some words you'll see below:

- **Parameters** are the `--parameter name=value` values you pass to `run`. Scripts
  receive them as environment variables named `ASTROMECH_PARAMETER_<NAME>`, so
  `--parameter group=my-group` becomes `ASTROMECH_PARAMETER_GROUP`.
- **Read-only** stages only look; they are always safe to run again.
- **Irreversible** stages make a change that can't simply be undone. If one
  starts and never reports back, Astromech won't run it again by itself; the
  run exits 3 so a person can take a look.
- A **check** is a small script that prints the current state. If it already
  matches what you want, the stage does nothing. That is why running the same
  run twice never makes the change twice.

The exit codes are listed in the [main README](../../README.md#exit-codes).

## hello

**File:** [hello](hello/runbook.py)

The simplest sample. It pretends to deploy a setting by writing keys into a
JSON file, so it runs anywhere with no cloud account. Its stages are Python
classes, each with `observe` (what's there now), `desired` (what we want) and
`act` (make it so).

**Parameters**

| Parameter | Meaning | Default |
| --- | --- | --- |
| `path` | The JSON file to write | `hello-world.json` |
| `value` | The value the `apply` stage sets | `on` |

**Stages**

1. `prepare` sets `prepared` to `yes` in the file.
2. `apply` sets `setting` to your `value`. It is **gated** (needs approval) and
   irreversible.
3. `verify` sets `verified` to `yes`.

**Run it**

```bash
astromech plan    --runbook samples.cli.hello:runbook
astromech run     --runbook samples.cli.hello:runbook --run-id demo-1 --resource demo --parameter path=hello-world.json --parameter value=on
astromech approve --runbook samples.cli.hello:runbook --run-id demo-1 --stage apply --by alice
astromech run     --runbook samples.cli.hello:runbook --run-id demo-1 --resource demo --parameter path=hello-world.json --parameter value=on
astromech status  --runbook samples.cli.hello:runbook --run-id demo-1
```

When it finishes, `hello-world.json` holds `prepared`, `setting` and `verified`.

## The JSON-file samples

**Files:** [script_python](script_python/runbook.py),
[script_pwsh](script_pwsh/runbook.py), [script_csharp](script_csharp/runbook.py)

These do the same job as `hello`, but each stage is a script instead of a
Python class. Pick the one in your language; they behave the same.

| Sample | Scripts | Needs |
| --- | --- | --- |
| `script_python` | [script_python/scripts](script_python/scripts) | Python |
| `script_pwsh` | [script_pwsh/scripts](script_pwsh/scripts) | `pwsh` on PATH (or set `ASTROMECH_SHELL_PWSH`) |
| `script_csharp` | [script_csharp/scripts](script_csharp/scripts) | .NET 10 SDK. The first run of each program builds it, which takes a few seconds |

Each folder has two scripts: a **set** script that writes a key to the file, and
a **get** script that prints a key (or `unset`).

**Parameters**

| Parameter | Meaning | Default |
| --- | --- | --- |
| `path` | The JSON file to write | `script-demo.json` |
| `value` | The value the `apply` stage sets | `on` |

**Stages**

1. `prepare` runs the set script to write `prepared = yes`.
2. `apply` runs the set script to write `setting = <value>`. It is **gated** and
   irreversible. Its check is the get script: if `setting` already equals
   `value`, the stage does nothing.
3. `verify` (read-only) runs the get script to print `setting`.

**Run it** (swap `script_python` for `script_pwsh` or `script_csharp`)

```bash
astromech run     --runbook samples.cli.script_python:runbook --run-id py-1 --resource demo --parameter path=script-demo.json --parameter value=on
astromech approve --runbook samples.cli.script_python:runbook --run-id py-1 --stage apply --by alice
astromech run     --runbook samples.cli.script_python:runbook --run-id py-1 --resource demo --parameter path=script-demo.json --parameter value=on
```

## script_bash_az

**File:** [script_bash_az](script_bash_az/runbook.py), scripts in
[script_bash_az/scripts](script_bash_az/scripts)

A first real Azure sample. It sets a tag named `astromech` on a resource group
you already have. Other tags on the group are left alone.

**Needs:** `bash` and `az` on PATH, and `az login`. In a pipeline, an AzureCLI
task or a federated login does the login for you.

**Parameters**

| Parameter | Meaning | Default |
| --- | --- | --- |
| `group` | The resource group to tag (must exist) | required |
| `value` | The tag's value | `on` |

**Stages**

1. `show` (read-only) prints the resource group.
2. `tag` sets `astromech=<value>` on the group. It is **gated**. A tag is easy
   to put back, so this stage is declared **reversible**: if a run dies part
   way, the next run simply tries again. Its check reads the tag, so if it's
   already set the stage does nothing.

**Run it**

```bash
astromech run     --runbook samples.cli.script_bash_az:runbook --run-id az-1 --resource my-group --parameter group=my-group --parameter value=on
astromech approve --runbook samples.cli.script_bash_az:runbook --run-id az-1 --stage tag --by alice
astromech run     --runbook samples.cli.script_bash_az:runbook --run-id az-1 --resource my-group --parameter group=my-group --parameter value=on
```

## The Cosmos DB failover samples

**Files:**

| Sample | Scripts | Needs |
| --- | --- | --- |
| [cosmos_failover_python](cosmos_failover_python/runbook.py) | [cosmos_failover_python/scripts](cosmos_failover_python/scripts) | Python, `az` |
| [cosmos_failover_pwsh](cosmos_failover_pwsh/runbook.py) | [cosmos_failover_pwsh/scripts](cosmos_failover_pwsh/scripts) | `pwsh`, `az` |
| [cosmos_failover_bash_az](cosmos_failover_bash_az/runbook.py) | [cosmos_failover_bash_az/scripts](cosmos_failover_bash_az/scripts) | `bash`, `az` |

All three need `az login` and do exactly the same thing. They move the write
region of an Azure Cosmos DB account to another region the account already
copies its data to.

This is a **planned failover**, for a drill or a move, while both regions are
up. If the current write region is down, Azure advises a *forced* failover
instead. These samples don't do that.

The account must write in **one** region. Accounts that write in several
regions have no single write region to move.

**Parameters**

| Parameter | Meaning | Example |
| --- | --- | --- |
| `group` | The account's resource group | `my-group` |
| `account` | The Cosmos DB account name | `my-account` |
| `region` | The region to write in after the failover. Must already hold a copy of the data. `West US` and `westus` both work | `westus` |

**Stages**

1. **`preflight`** (read-only) checks that the failover can work. It stops the
   run, before anyone is asked to approve, if the account:
   - writes in more than one region,
   - is busy or unhealthy (its state is not `Succeeded`), or
   - has no copy of the data in `region`.

   It reports every problem it finds at once.
2. **`failover`** moves the writes. It is **gated**, so the first run stops
   here (exit 2). It is **irreversible**, because it moves live traffic.
   - Before it runs, its check reads the current write region. If the account
     already writes in `region`, nothing happens.
   - It makes `region` the top priority and keeps the other regions in their
     old order, then waits for Azure to finish (up to an hour).
   - Afterwards the check runs again, and the stage only passes if the account
     now writes in `region`.
   - If the run dies part way, the failover isn't sent again. The next run
     runs the stage's busy check (is the account "Updating"?). While Azure is
     still working it waits, and a run that waits its full time exits 6:
     run it again to keep waiting. Once Azure settles, the check decides.
   - Only when Azure is doing nothing and the write region has not moved does
     the run exit 3, so a person can check the account.
3. **`verify`** (read-only) takes a fresh look and passes only if the account
   writes in `region` and is healthy.

**Run it** (swap `cosmos_failover_python` for `cosmos_failover_pwsh` or
`cosmos_failover_bash_az`)

```bash
astromech plan    --runbook samples.cli.cosmos_failover_python:runbook
astromech run     --runbook samples.cli.cosmos_failover_python:runbook --run-id cf-1 --resource my-account --parameter group=my-group --parameter account=my-account --parameter region=westus
astromech approve --runbook samples.cli.cosmos_failover_python:runbook --run-id cf-1 --stage failover --by alice --evidence CHG-123
astromech run     --runbook samples.cli.cosmos_failover_python:runbook --run-id cf-1 --resource my-account --parameter group=my-group --parameter account=my-account --parameter region=westus
astromech audit   --runbook samples.cli.cosmos_failover_python:runbook --run-id cf-1
```

To fail back, start a new run (a new `--run-id`) with the old region as
`region`.

## The Cosmos failover in an Azure deploymentScript

**Guide:** [samples/deployment-script](../deployment-script/README.md)

Runs the `cosmos_failover_bash_az` runbook in an Azure deploymentScript, a
container that Azure starts from a template, instead of on your machine or
a pipeline agent. It comes in three standalone versions: Bicep, ARM JSON and
Terraform (azapi). It has a sample Azure DevOps pipeline that shows the
script's log live and records who approved, from an environment approval, as
a separate approver identity.
Reruns use `forceUpdateTag` and the same run id, so a run carries on from
where it stopped. The templates are in [samples/bicep](../bicep/README.md),
[samples/arm](../arm/README.md) and [samples/terraform](../terraform/README.md),
and the [deploymentScript guide](../deployment-script/README.md) has the setup
steps.

## When something goes wrong

| You see | What it means | What to do |
| --- | --- | --- |
| Exit 1 | A stage failed. The reason is printed | Fix the cause. If the stage shows as `FAILED`, reopen it with the command it prints. Then run the same run id again |
| Exit 2 | Waiting for approval | Run `astromech approve`, then `run` again |
| Exit 3 | Outcome unknown: a stage started and never reported back | Check the real system. If nothing changed, `astromech reopen --stage <stage> --reason "..." --confirm-irreversible`, then run again |
| Exit 4 | Another run holds the resource | Wait, then try again |
| Exit 5 | The runbook's code or scripts changed since the run began | Put the old code back, or have an approver run `astromech repin` |
| Exit 6 | Paused: Azure is still working on a step. Nothing is wrong | Run the same run id again; it carries on waiting |
| `set the run parameter group=<...>` | A parameter is missing | Add the `--parameter` it names |
| `az is not on PATH` | The Azure CLI isn't installed or found | Install `az` and run `az login` |
| `Astromech will not run az work on this account` | az is signed in to a work or blocked account | Sign az in to a personal account (see [the az account guard](#the-az-account-guard)), then run again |

## child_runbook

[child_runbook](child_runbook/runbook.py) has two stages, each a runbook in an
Azure Automation account, started as its own job with
`AutomationRunbookStage`. The children are the same as the Automation
sample's ([children](../automation/child-runbook/children)): `Astro-Child-Py`,
a Python 3.10 runbook, and `Astro-Child-PS51`, a PowerShell 5.1 runbook with a
`Message` parameter. `ps51-child` is gated and irreversible.

1. Publish the two children in the account, with those names and types.
2. Give the identity Astromech signs in with the Automation Job Operator role
   on the account.
3. Set `ASTROMECH_AUTOMATION_ACCOUNT_ID` to the account's resource id, then run:

   ```bash
   astromech run --runbook samples.cli.child_runbook:runbook --run-id child-1 \
       --resource demo --parameter message="hello from the parent"
   ```

4. It stops at `ps51-child` (exit 2). Approve it, then run the same command again.
