# Astromech user guide

Astromech wraps your runbooks in the safety machinery that Azure Automation and
plain pipeline scripts lack: approval gates, a resume ledger, one worker per
resource at a time, a pin on the runbook's code, and a hash-chained audit trail.

It comes in two forms that share one storage layout:

| | **Part 1: Astromech CLI** | **Part 2: Astromech.Automation** |
| --- | --- | --- |
| Language | Python 3.11+ | PowerShell 7.4+ |
| Runs in | Your machine, any CI agent, or an Azure deploymentScript | An Azure Automation job |
| Stages are | Python classes, scripts (`ScriptStage`), or Automation runbooks of any type (`AutomationRunbookStage`) | PowerShell script blocks, scripts (`New-AstroScriptStage`), or Automation runbooks of any type (`New-AstroRunbookStage`) |

Each tool can read the other's runs, so you can, for example, check a
PowerShell run's audit trail with the Python code.

**Contents**

- [Part 1: Astromech CLI](#part-1-astromech-cli)
  - [1. Install](#1-install)
  - [2. Quick start](#2-quick-start)
  - [3. Write a runbook](#3-write-a-runbook)
  - [4. CLI reference](#4-cli-reference)
    - [The SQLite store](#the-sqlite-store)
    - [The panel](#the-panel)
    - [Runbook sets](#runbook-sets)
    - [Variable groups](#variable-groups)
    - [Scomp Trace](#scomp-trace)
  - [5. Use the Azure CLI safely: the az guard](#5-use-the-azure-cli-safely-the-az-guard)
  - [6. Choose an audit store](#6-choose-an-audit-store)
  - [7. Call it from a pipeline or any other tool](#7-call-it-from-a-pipeline-or-any-other-tool)
  - [8. Troubleshooting](#8-troubleshooting)
- [Part 2: Astromech.Automation](#part-2-astromechautomation)
  - [Built for the Automation sandbox](#built-for-the-automation-sandbox)
  - [1. Install](#1-install-1)
  - [2. Try it on Azurite](#2-try-it-on-azurite)
  - [3. Write a runbook](#3-write-a-runbook-1)
  - [4. Commands](#4-commands)
  - [5. Gates, and who supplies the approver](#5-gates-and-who-supplies-the-approver)
  - [6. The 3-hour limit and the `paused` outcome](#6-the-3-hour-limit-and-the-paused-outcome)
  - [7. Outcomes](#7-outcomes)
  - [8. Storage shared with the CLI](#8-storage-shared-with-the-cli)
  - [9. Troubleshooting](#9-troubleshooting)
- [Samples](#samples)
- [Words used in this guide](#words-used-in-this-guide)

---

# Part 1: Astromech CLI

## 1. Install

**You need:** Python 3.11 or later, and Git.

**You need these only for script stages** in that language:

| Tool | For | Override the path with |
| --- | --- | --- |
| `pwsh` (PowerShell 7) | `ScriptStage(..., shell="pwsh")` | `ASTROMECH_SHELL_PWSH` |
| `powershell` (Windows PowerShell 5.1, Windows only) | `ScriptStage(..., shell="powershell")` | `ASTROMECH_SHELL_POWERSHELL` |
| `bash` | `ScriptStage(..., shell="bash")` | `ASTROMECH_SHELL_BASH` |
| `dotnet` (.NET 10 SDK) | single-file C#, `shell="dotnet"` | `ASTROMECH_SHELL_DOTNET` |
| `az` (Azure CLI) | scripts that call Azure | (found on PATH) |

Python script stages use the same Python that runs Astromech. Each override must
be an absolute path. On Windows, `bash` prefers Git for Windows' bash over the
WSL launcher.

**Get the code and install it:**

```bash
git clone https://github.com/Sweattle/Astromech.git
cd Astromech
python -m venv .venv
.venv/Scripts/activate        # Windows; on Linux or macOS: source .venv/bin/activate
pip install --require-hashes -r requirements.txt
pip install --no-deps -e .
```

This gives you the `astromech` command (`python -m astromech` works too). The
first line installs the dependencies at the exact versions in the lockfile, and
pip refuses any file whose hash doesn't match. `pip install -e .` alone also
works, with whatever versions PyPI has today. For development, install the dev
lockfile and run the checks:

```bash
pip install --require-hashes -r requirements-dev.txt
pip install --no-deps -e .
pytest
mypy
pip-audit --disable-pip -r requirements.txt -r requirements-dev.txt
```

**Changing a dependency.** Edit `pyproject.toml`, then make the lockfiles again:

```bash
pip-compile --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url --output-file requirements.txt pyproject.toml
pip-compile --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url --extra dev --output-file requirements-dev.txt pyproject.toml
```

Dependabot proposes updates to both files, and to the actions CI uses, every
week. They go to `develop`, and security fixes go to `main`. Minor and patch
updates merge themselves once CI passes. Major versions wait for you.

CI (`.github/workflows/ci.yml`) runs mypy, both test suites (with Azurite) and
pip-audit on every push and pull request.

Check the install. `plan` only lists stages, so it needs no storage:

```bash
astromech plan --runbook samples.cli.hello:runbook
```

## 2. Quick start

This runs the `hello` sample on your own computer. It "deploys" a setting into a
JSON file, so it touches nothing real. You don't need a cloud account.

First [install Astromech](#1-install). Run every command from the repository
folder, with the virtual environment on.

### Run it from the panel

**Step 1. Open the panel:**

```bash
astromech ui --runbook samples.cli.hello:runbook
```

Your browser opens on a control panel. If it doesn't, open the address the
command prints. Keep that address to yourself, because it can start and approve
runs.

**Step 2. Start a run.** Type `demo` in **Acts on**, then press **Run**.
`prepare` runs. Then the run stops before `apply`, which needs a person's
approval, and **Needs you** lights up blue.

**Step 3. Approve it.** The middle of the panel shows what you would be
approving. Press **Approve**. `apply` and `verify` run, and every stage shows
**Done**.

`hello-world.json`, in the same folder, now holds `prepared`, `setting` and
`verified`. To close the panel, press Ctrl+C in the terminal.

[The panel](#the-panel) covers everything else it can do. To see a longer
runbook, open the pretend region failover:

```bash
astromech ui --runbook samples.cli.region_failover:runbook --resource pretend-region
```

### Run it from the command line

A pipeline does the same thing with commands.

**Step 1. Keep the history in a local file.** The command line uses Azure unless
you say otherwise:

```bash
export ASTROMECH_STORE=sqlite     # PowerShell: $env:ASTROMECH_STORE = "sqlite"
```

**Step 2. Start a run:**

```bash
astromech run --runbook samples.cli.hello:runbook --run-id demo-1 --resource demo --parameter value=off
```

It does `prepare`, then stops before `apply` and exits **2** (waiting for
approval). That is expected:

```
Stage 1 of 3: prepare started
Stage 1 of 3: prepare done in 0.0s
Stage 2 of 3: apply is waiting for approval
...
WARNING: Run demo-1 is waiting for approval at stage apply. Approve it with: astromech approve --run-id demo-1 --stage apply
```

**Step 3. Approve it**, then run the same run id again:

```bash
astromech approve --runbook samples.cli.hello:runbook --run-id demo-1 --stage apply --by alice --evidence CHG-1
astromech run --runbook samples.cli.hello:runbook --run-id demo-1 --resource demo --parameter value=off
```

`prepare` is skipped because it is already done. `apply` and `verify` run, and
the command exits **0**.

**Step 4. Look at the run and its audit trail:**

```bash
astromech status --runbook samples.cli.hello:runbook --run-id demo-1
astromech audit --runbook samples.cli.hello:runbook --run-id demo-1
```

`audit` lists every record (run started, intent recorded, stage completed,
approval recorded...) and ends with `Hash chain intact. Last hash: ...`.

> **Tip:** set `ASTROMECH_RUNBOOK=samples.cli.hello:runbook` and
> `ASTROMECH_RUN_ID=demo-1` to stop typing `--runbook` and `--run-id`.

### Where to go next

| I want to | Go to |
| --- | --- |
| Write a runbook of my own | [Write a runbook](#3-write-a-runbook) |
| Run several runbooks in order | [Runbook sets](#runbook-sets) |
| Know what the local file does and doesn't protect | [The SQLite store](#the-sqlite-store) |
| Try the Azure stores without an Azure account | [Azurite](#try-the-azure-stores-on-azurite) |
| Start runs from a pipeline | [Call it from a pipeline](#7-call-it-from-a-pipeline-or-any-other-tool) |

## 3. Write a runbook

### Stages and handlers

A runbook is an ordered list of `(Stage, handler)` pairs. You write the
handlers; Astromech owns the lease, the ledger, the gates and the audit.

```python
from astromech.models import Reversibility, Stage
from astromech.runner import Runbook, StageContext


class SetSetting:
    def observe(self, ctx: StageContext) -> str:       # what is there now
        return read_setting(ctx.resource_id)

    def desired(self, ctx: StageContext) -> str | None:  # what it should be when done
        return ctx.parameters["value"]

    def act(self, ctx: StageContext) -> None:          # make it so
        write_setting(ctx.resource_id, ctx.parameters["value"])


runbook = Runbook("deploy", [
    (Stage("prepare"), Prepare()),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True), SetSetting()),
    (Stage("verify", Reversibility.READ_ONLY), Verify()),
])
```

- **Ids.** Runbook and stage ids use lowercase letters, digits and `-`, up to 63
  characters, starting with a letter or digit. Stage ids must be unique.
- **`observe` and `desired`.** Before acting, the Runner compares them. If the
  world is already in the desired state, `act` is skipped. After `act`, the
  result is checked against `desired`. Return `None` from `desired` only when
  nothing observable tells "done" from "not done"; the stage then runs at most
  once.
- **`act`.** Return `None` when the work is finished. To make a failure safe to
  retry, raise `PreIssuanceFailure` (nothing started) or
  `ProviderTerminalFailure` (definitely refused), both from
  `astromech.operations`. Any other exception means "outcome unknown".
- **`ctx`** gives you `runbook_id`, `run_id`, `resource_id`, `stage`, `parameters`
  and `fencing_token`. Call `ctx.ensure_lease()` between side effects in a long
  `act`.

### Parameters

A runbook can say what parameters it needs. Each `Parameter` has a name, a plain
description, whether it is required, and optionally a default. Names, values and
defaults are all text.

```python
from astromech.models import Parameter, Stage
from astromech.runner import Runbook, StageContext


class Greet:
    def observe(self, ctx: StageContext) -> str:
        return "not greeted"

    def desired(self, ctx: StageContext) -> str | None:
        return None

    def act(self, ctx: StageContext) -> None:
        print(ctx.parameters["greeting"], ctx.parameters["name"])


runbook = Runbook("greet", [(Stage("greet"), Greet())], parameters=[
    Parameter("name", "Who to greet.", required=True),
    Parameter("greeting", "What to say.", default="hello"),
    Parameter("note", "Anything else to record."),
])
```

**A few choices.** With `choices`, a parameter takes one of those values and nothing else.
The panel has a button for each, and starts with what the last run had:

```python
from astromech.models import Choice, Parameter

Parameter("models", "Which AI does the work", default="ClaudeCode", choices=(
    Choice("ClaudeCode", "CC-2", "Claude Code"),
    Choice("Codex", "C0-DX", "Codex"),
    Choice("Grok", "GR-0K", "Grok"),
    Choice("Gemini", "GM-N1", "Gemini"),
))
```

A run gets the `value`, which is also what you type. The name and the description are for
the panel. A runbook that lets you pick an AI should call the parameter `models`: the
panel calls it the Droid hold, and `--models Codex` is short for
`--parameter models=Codex`, for `run` and `ui`, with a set too.

**What `run` refuses.** For a new run, `run` exits 64 (`bad-request`) if a
required parameter with no default is missing, or if you give a name the runbook
does not declare. One message names them all. Giving one parameter two different
values in one command (two `--parameter` flags, or `--parameters-file` against
`--parameter`) is refused too. A refused new run leaves nothing behind.

**Defaults.** A new run fills in the default of each parameter you leave off, even a
required one, and saves it with the run. An optional parameter with no default that
you leave off is absent from `ctx.parameters`. An empty value (`--parameter greeting=`)
is a value: it is not replaced by the default.

**Re-runs.** Run the same run id again to carry on. You may leave parameters off:
the run keeps the values it saved, even if the runbook's default has since
changed or gone. A value you give must be the same as the one the run began
with. A different value, or a value for a parameter the run began without, is
refused (exit 64), even after `repin` and even if the run is finished.

**Changing the parameters of a half-finished run.** A half-finished run cannot carry
on with a version that gains a required parameter (unless that parameter has a default),
or that removes or renames one the run has a value for, even after `repin`.
`run` exits 64 and names the parameter: use a new run id, or put the old code back.
If a new version adds a parameter with a default, the run carries on and its stages
see the default; the saved parameters are not changed.

To remove a runbook's last parameter, write `parameters=[]`. If you delete the `parameters`
argument altogether, the runbook declares nothing, so none of these checks
apply.

**`plan`** lists each declared parameter with its description, whether it is
required, and its default. `plan --json` has a top-level `parameters` list in
declared order; each item has `name`, `description`, `required` (true or false)
and `default` (text, or null when there is none). With `parameters=[]` it says
`Parameters: none`, and the JSON list is empty.

A runbook that declares no parameters accepts any name, needs exactly the same
parameters on a re-run, and lets a later `--parameter` win.

### Slow Azure changes: surviving a restart

Some Azure changes (a Cosmos DB failover) answer "202 Accepted" at once and
then work for a long time. If the worker dies during that wait, the next run
must not send the change again, and must not give up on it either. Give the
Runner a way to find out what Azure is doing:

| You add | What it is | When it helps |
| --- | --- | --- |
| `ctx.save_operation(url)` inside `act` | Saves the `Azure-AsyncOperation` (or `Location`) header of the 202 answer to the ledger, at once | The next run knows the request landed, and where to ask about it |
| `operation_status(ctx, url)` on the handler | GETs that URL with your Azure sign-in. `arm_operation_status(status_code, body)` from `astromech.operations` reads the answer for you | The Runner asks it how the operation is going |
| `busy(ctx)` on the handler | Returns `True` while the resource is mid-change (Cosmos: `provisioningState` is not `Succeeded`), `False` once settled | The fallback when there is no URL, or it can't be read |

With these, `act` can send the request, call `ctx.save_operation(url)` and
simply return. The Runner then waits: it asks every 30 seconds
(`Runner(operation_poll=...)`) for up to an hour (`operation_wait=...`).

| What the Runner finds | What happens |
| --- | --- |
| Azure is still working | It waits. Out of time: outcome `paused` (exit 6). Run the same run id again to keep waiting |
| Azure can't be asked just now (throttled, a dropped connection) | It asks again. Once the URL has said Azure is working, only a clear answer from it ends the wait. If the URL can't be asked three times running, the busy check decides. Without one, the stage completes if `observe` shows the desired state; otherwise exit 3, and the same run id asks again |
| There is no URL, and the busy check fails after it has said `True` | It asks again. Three failures running end the wait with exit 3 |
| Azure no longer has the operation (it keeps them only for a while) | The busy check and `observe` decide |
| Azure says succeeded, or the resource has settled and `observe` shows the desired state | The stage completes |
| Azure says failed | The stage fails, with Azure's reason |
| Nothing is in flight and the change is not there | Exit 3, as before. It was refused or never arrived, and nothing can tell which, so a person decides |

An irreversible step is never sent twice in any of these cases. A reversible one
is sent again only once nothing seems to be in flight and the change is not
there. The saved URL stays in the ledger; it is not written to the log or the audit trail.

The CLI loads a runbook by `package.module:name`, where `name` is a `Runbook`
or a function with no arguments that returns one. The current folder is
searched first.

### Gates

`gated=True` means a stage needs a recorded approval before it runs. A run that
reaches it stops with outcome `waiting-for-approval` (exit 2). After someone
runs `astromech approve`, the next `run` of the same run id carries on.

Approvals live in their own table (`astromechapprovals`). Give the identity that
runs runbooks **read-only** access to it, and only the approver identity write
access. Then a run can never approve its own gate. Astromech records whoever
`--by` names, plus your pointer to the evidence (`--evidence`). The first
approval for a stage stands.

**Which names are checked.** Each audit record names the identity that wrote
it, read from that identity's own sign-in token (its object id and app id), so
it can't be made up. The people's names, `--by` and `--started-by`, are what
the caller says: Astromech can't see who clicked approve in your pipeline. The
samples look them up from the platform's own approval record, and the audit
trail shows which verified identity recorded each one.

Every `run` checks the first part for you. It tries to write a throwaway row to
the approvals table (and deletes it). If that works, the run refuses to start
(exit 64) and says which grant to change: a role on the whole storage account
includes the approvals table. `--allow-self-approval`
(`ASTROMECH_ALLOW_SELF_APPROVAL=true`) runs anyway, with a warning, for a trial.
A local emulator is never checked: there every caller uses the same account key.

For four eyes, add `--require-distinct-approver`
(`ASTROMECH_REQUIRE_DISTINCT_APPROVER=true`) to `approve`. It refuses an
approval whose only approver is the person who started the run
(`--started-by`). `--by` may list several people, separated by commas; one who
didn't start the run is enough. Names are compared ignoring case, so start and
approve must name people the same way: both logins, or both email addresses.

### Reversibility

| Value | Meaning | If the worker dies mid-stage |
| --- | --- | --- |
| `REVERSIBLE` (default) | Safe to do again | Next run tries again |
| `READ_ONLY` | Changes nothing | Next run tries again |
| `SOFT_GATE` | Treated like reversible for re-runs | Next run tries again |
| `IRREVERSIBLE` | Cannot simply be undone | Never re-run by itself. With a saved operation URL or a busy check the next run waits for Azure ([above](#slow-azure-changes-surviving-a-restart)); otherwise exit 3 for a person to check |
| `POINT_OF_NO_RETURN` | As irreversible | As irreversible |

When an irreversible stage is stuck, check the real system. If the step did not
happen, use `astromech reopen ... --confirm-irreversible` and run again.

### Script stages (`ScriptStage`)

If a step already exists as a script, run it as a stage:

```python
from astromech.scripts import ScriptStage, from_parameter

runbook = Runbook("tag-group", [
    (Stage("show", Reversibility.READ_ONLY),
     ScriptStage("scripts/show_group.sh", shell="bash", needs_az=True)),
    (Stage("tag", gated=True),
     ScriptStage("scripts/set_tag.sh", shell="bash", needs_az=True,
                 check="scripts/get_tag.sh", want=from_parameter("value", "on"))),
])
```

| Argument | What it does | Default |
| --- | --- | --- |
| `script` | The `.py`, `.ps1`, `.sh` or `.cs` file. Relative paths start from the folder of the module that creates the stage | required |
| `shell` | `python`, `pwsh`, `powershell` (Windows PowerShell 5.1), `bash` or `dotnet` | required |
| `args` | Fixed arguments, as a list of strings | none |
| `check`, `want` | `check` prints the current state on its last line; `want` is the state to reach (a string, or `from_parameter("name", default)`). Give both or neither | none |
| `busy_check` | A read-only script that prints `busy` or `idle` on its last line: is the resource mid-change? A run that finds the stage started but not finished waits while it says `busy`, and never runs the script twice | none |
| `timeout` | Seconds before the script, and everything it started, is stopped at once (no traps run). Its outcome is then unknown | 3600 |
| `heartbeat` | Seconds of silence before a `still running, 4m10s elapsed` line. `None` turns it off | 30 |
| `env` | Extra environment variables (not secrets) | none |
| `cwd` | Where the script runs | current folder |
| `needs_az` | Check the az account before the script runs (see [section 5](#5-use-the-azure-cli-safely-the-az-guard)) | `False` |

How a script stage behaves:

- **Exit 0** means done. Any other code fails the stage, with the code and the
  end of stderr as the reason. A missing interpreter fails it as "safe to re-run".
- **Parameters** arrive as environment variables `ASTROMECH_PARAMETER_<NAME>`
  (upper case; other characters become `_`). The script also gets
  `ASTROMECH_RUNBOOK_ID`, `ASTROMECH_RUN_ID`, `ASTROMECH_STAGE`,
  `ASTROMECH_RESOURCE_ID` and `ASTROMECH_FENCING_TOKEN`. No shell is involved, so
  no parameter can be read as a command.
- **Pipeline tokens are held back.** The script inherits the worker's
  environment *except* the pipeline's sign-in tokens and Astromech's storage
  key: `SYSTEM_ACCESSTOKEN`, `ACTIONS_ID_TOKEN_REQUEST_TOKEN`,
  `ACTIONS_ID_TOKEN_REQUEST_URL`, `ACTIONS_RUNTIME_TOKEN`, `ACTIONS_RUNTIME_URL`,
  `ACTIONS_RESULTS_URL`, `ACTIONS_CACHE_URL`, `GITHUB_TOKEN`, `GH_TOKEN` and
  `ASTROMECH_TABLE_CONNECTION_STRING`. Astromech has already signed in with
  them; a script that had them could sign in as the runner or leak them. The
  log names what was held back (never the values). A script that really needs
  one gets it only if the stage names it in `env`. Managed identity variables
  (`IDENTITY_ENDPOINT`, `IDENTITY_HEADER`) are passed on, so
  `az login --identity` still works.
- **Output** streams to the log as it comes, with secret-looking strings masked.
  The audit record gets the exit code, SHA-256s of the script and its output,
  and the end of the output.
- **With a check**, a re-run that finds the state already there does nothing,
  and a script that exits 0 without reaching it fails. **Without a check**, the
  stage runs at most once.

### Automation runbooks as stages (`AutomationRunbookStage`)

A stage can be a runbook in an Azure Automation account, of any type
Automation runs: PowerShell 7.x or 5.1, Python 3, PowerShell Workflow or
graphical. The stage starts it as its own Automation job and waits for the job
to end:

```python
from astromech.automation_jobs import AutomationRunbookStage

runbook = Runbook("rotate-key", [
    (Stage("rotate", Reversibility.IRREVERSIBLE, gated=True),
     AutomationRunbookStage("Rotate-Key-PS51", account_id=ACCOUNT,
                            parameters={"Vault": from_parameter("vault")})),
])
```

| Argument | What it does | Default |
| --- | --- | --- |
| `runbook` | The child runbook's name in the account | required |
| `account_id` | The Automation account's resource id (`/subscriptions/.../providers/Microsoft.Automation/automationAccounts/<name>`) | `ASTROMECH_AUTOMATION_ACCOUNT_ID` |
| `parameters` | The child's parameters: text (numbers and bools are sent as text), or a function of the stage context such as `from_parameter("name")` | none |
| `run_on` | A Hybrid Runbook Worker group to run the job on | in Azure |
| `check`, `want` | A function that reports the state once the job has ended, and the state to reach. Give both or neither | none |
| `credential` | The Azure sign-in (a `TokenCredential`, or a function returning one) | the managed identity |

How it keeps the guarantees:

- **The job is started at most once per attempt.** The stage picks the job's
  name (a GUID) and saves it in the ledger before it asks Azure to create the
  job. A run that dies part way finds the name and asks Azure about that job.
  It never creates a second one.
- **Long jobs.** While the job runs, the Runner reads its status every
  `operation_poll`. When `operation_wait` is used up, the run ends `paused` and
  the job keeps running. Running the same run id again waits for the same job.
- **How it ends.** `Completed`: the check (if any) has the last word.
  `Failed` or `Stopped`: the stage fails, with the job's exception.
  `Suspended`, `Blocked` or `Disconnected`: the run stops for a person (exit 3).
  Resume or stop the job in the account, then run the same run id again.
- **A refused create** (no such runbook, a bad parameter, no permission) fails
  the stage as "safe to re-run": no job exists.
- **When it cannot be told whether the create landed** (a server error, a
  lost answer), the name stays saved. A reversible stage creates the job under
  that same name on the next run if Azure has none. An irreversible one stops
  for a person (exit 3) and is not started again by itself.
- **The next stage never overlaps the job.** Even if the check already shows
  the desired state, the stage waits for the job to end.

The identity needs to create and read jobs in the account; the built-in
Automation Job Operator role covers both. The child runbook's own code lives in
the Automation account and is not part of the version pin; the runbook file
that names it and its parameters is. Python runbooks read positional arguments
(`sys.argv`), not named parameters. The sample is
[samples/cli/child_runbook](../samples/cli/child_runbook/runbook.py).

### Version pin and repin

A run can wait at a gate for days. If someone edits the runbook in the
meantime, the resume would run code nobody approved. So a run is pinned to a
fingerprint of its runbook when it starts. A later `run`, `approve` or `reopen`
that finds different code does nothing and exits **5** (`runbook-changed`).
Putting the old code back resumes the run.

The fingerprint covers the stage declaration, the module the `Runbook` is built
in, each handler's module, every `.py` file in those modules' package folders,
and each `ScriptStage`'s script and check. Line endings are ignored. It does not
cover third-party packages, Astromech itself, or files you don't list. Add those
and a readable label like this:

```python
runbook = Runbook("deploy", [...], version="1.4.0",
                  sources=["scripts/apply.ps1", "templates"])
```

**To accept a change for one run**, an approver runs `repin` with the new code
checked out:

```bash
astromech repin --runbook samples.cli.hello:runbook --run-id 42 --by alice --reason "fix for the verify step"
```

`repin` writes to the approvals table (which the runner identity can only read)
and to the audit trail, with both fingerprints. The next `run` moves the pin and
carries on. A repin accepts one change, from the pinned code to the code `repin`
ran with; a further edit needs another. Approvals already given stay in force.

## 4. CLI reference

### Commands

| Command | What it does | Needs |
| --- | --- | --- |
| `plan` | Lists the stages and any declared [parameters](#parameters). With `--run-id`, shows where that run is | `--runbook` |
| `run` | Runs or resumes a run. Safe to repeat with the same run id | `--run-id`, `--resource` |
| `status` | One line per stage for a run | `--run-id` |
| `approve` | Records who approved a gated stage | `--run-id`, `--stage`, `--by` |
| `reopen` | Puts a failed or in-progress stage back to "not started" | `--run-id`, `--stage`, `--reason`, `--by` |
| `repin` | Accepts that the runbook's code changed since a run began | `--run-id`, `--by`, `--reason` |
| `audit` | Prints a run's audit trail and checks its hash chain | `--run-id` |
| `ui` | Runs a runbook, or a set of them, from a page in the browser. See [The panel](#the-panel) | `--runbook`, `--set` or `--sets` |
| `scomp` | Shows a live log in the browser. See [Scomp Trace](#scomp-trace) | A log file or folder |
| `groups` | Lists and changes [variable groups](#variable-groups) | A groups file |

`plan`, `run`, `status`, `approve`, `reopen`, `repin`, `audit` and `pause` also
take `--set FILE` in place of `--runbook`. See
[Running a set from the command line](#running-a-set-from-the-command-line).

Command-specific options:

| Option | Command | Meaning |
| --- | --- | --- |
| `--resource` (or `ASTROMECH_RESOURCE`) | `run` | What the run acts on. One lease per resource |
| `--parameter KEY=VALUE` | `run` | A run parameter; repeat for more |
| `--parameters-file` | `run` | A JSON object of string parameters |
| `--started-by` | `run` | Who asked for the run. Default `BUILD_REQUESTEDFOR`, then your user name, then `astromech-cli` |
| `--wait-ok` | `run` | Exit 0 instead of 2 when the run stops at a gate |
| `--allow-self-approval` (or `ASTROMECH_ALLOW_SELF_APPROVAL=true`) | `run` | Run even if this identity can write approvals. Trials only |
| `--evidence` (or `--reference`) | `approve` | Where the approval is recorded: a URL or ticket id |
| `--require-distinct-approver` (or `ASTROMECH_REQUIRE_DISTINCT_APPROVER=true`) | `approve` | Four eyes: refuse if the only approver started the run |
| `--confirm-irreversible` | `reopen` | Required to reopen an irreversible stage |
| `--set FILE` | all but `scomp` | A [runbook set](#runbook-sets). Not with `--runbook` |
| `--name RUNBOOK` | with `--set` | One runbook of the set (`groups use`: what the group is for) |
| `--environment NAME` | `plan`, `run` with `--set` | The set's environment |
| `--group NAME[=RUNBOOK]` | `plan`, `run` with `--set` | Use this group, for the whole set or one runbook, instead of the set's own; repeat for more |
| `--groups-file` | `plan`, `run`, `groups`, `ui` | Where the variable groups are |

`reopen --by` defaults to `BUILD_REQUESTEDFOR` or your user name. `approve` and
`repin` have no default for `--by`.

### Settings

Every setting is a flag or an environment variable, so a pipeline can set them
once.

| Flag | Environment variable | Default |
| --- | --- | --- |
| `--runbook` | `ASTROMECH_RUNBOOK` | none |
| `--run-id` | `ASTROMECH_RUN_ID`, then `BUILD_BUILDID` | none |
| `--store` | `ASTROMECH_STORE` | `azure` (or `sqlite`, see [The SQLite store](#the-sqlite-store)) |
| `--sqlite-path` | `ASTROMECH_SQLITE_PATH` | `.astromech/state.db` (with `--store sqlite`) |
| `--table-endpoint` | `ASTROMECH_TABLE_ENDPOINT` | none |
| `--table-connection-string` | `ASTROMECH_TABLE_CONNECTION_STRING` | none (for a local emulator only; refused unless every endpoint is on this machine, and refused together with `--table-endpoint`) |
| `--table-name` | `ASTROMECH_TABLE_NAME` | `astromech` |
| `--approvals-table` | `ASTROMECH_APPROVALS_TABLE` | `astromechapprovals` |
| `--credential` | `ASTROMECH_CREDENTIAL` | `managed-identity` (or `azure-pipelines`, `github-actions`) |
| `--client-id` | `ASTROMECH_CLIENT_ID` | none (user-assigned managed identity) |
| `--workload-identity` | `ASTROMECH_WORKLOAD_IDENTITY` | a label: the sign-in's client id, `managed-identity` or `connection-string`. The audit trail records the identity read from the token after it. With `--store sqlite`, the default is your user name |
| `--audit-store` | `ASTROMECH_AUDIT_STORE` | `blob` (or `table`, `file`; anything else is refused); with `--store sqlite`, `table` (or `file`) |
| `--audit-table` | `ASTROMECH_AUDIT_TABLE` | `astromechaudit` |
| `--audit-container` | `ASTROMECH_AUDIT_CONTAINER` | `astromech-audit` |
| `--blob-endpoint` | `ASTROMECH_BLOB_ENDPOINT` | the table endpoint's account |
| `--audit-allow-mutable` | `ASTROMECH_AUDIT_ALLOW_MUTABLE=true` | off |
| `--audit-file` | `ASTROMECH_AUDIT_FILE` | `astromech-audit.jsonl` |
| `--lease-ttl` | `ASTROMECH_LEASE_TTL` | `300` seconds |
| `--result-file` | `ASTROMECH_RESULT_FILE` | none |
| `--groups-file` | `ASTROMECH_GROUPS_FILE` | `variable-groups.json` beside the SQLite file; none with another store |
| `--log-format` | `ASTROMECH_LOG_FORMAT` | `auto` (or `plain`, `azure-devops`) |
| `--json` | | off: print only the JSON result |
| `-v`, `--verbose` | | off |

The state, approvals and audit tables must all have different names.

**Signing in.** With `--table-endpoint`, Astromech signs in with a managed
identity by default. With `--credential azure-pipelines` it uses the pipeline's
service connection by workload identity federation, with no secrets. That needs
`AZURESUBSCRIPTION_TENANT_ID`, `AZURESUBSCRIPTION_CLIENT_ID`,
`AZURESUBSCRIPTION_SERVICE_CONNECTION_ID` (an `AzureCLI@2` task sets these) and
`SYSTEM_ACCESSTOKEN`, which you must map yourself:
`env: SYSTEM_ACCESSTOKEN: $(System.AccessToken)`.

With `--credential github-actions` it signs in from a GitHub Actions job by
workload identity federation, also with no secrets. That needs
`AZURE_TENANT_ID` and `AZURE_CLIENT_ID` (the app whose federated credential
trusts the repository), and `permissions: id-token: write` on the job. The
[GitHub Actions samples](../samples/github-actions/README.md) show it.

### The SQLite store

`--store sqlite` keeps the runs, approvals and audit trail in one local file
instead of Azure Tables. It needs no storage account, no emulator and no
sign-in. The [quick start](#2-quick-start) uses it. The panel does too, without being
asked. For the command line, set `ASTROMECH_STORE=sqlite` or give `--store sqlite`.

The file is `.astromech/state.db` under the folder you run from, so run from the same
folder each time, or set `--sqlite-path`. A different folder (or `--sqlite-path`) is a
different store: it shares no lease or history, so a run that finished in one can act
again in the other.

The file holds run parameters in clear text, and the audit trail can hold script
output, so don't commit or share it.

The audit trail goes to a table in the same file (`--audit-store table`, the
default here) or to a JSON-lines file (`--audit-store file`). `blob` is not
available, and `--table-endpoint` and `--table-connection-string` are refused.

Its limits:

- It is for **one person on one machine**.
- Anyone who can write the file can change state, approvals and the audit trail.
  Keeping approvals in their own table protects nothing here.
- A gate is a **pause, not a second person's approval**: whoever runs a runbook
  can also approve it, under any name.
- The identity recorded in the audit trail is your user name or
  `--workload-identity`, marked `(local: not verified)`.
- Keep the file on a **local disk, not a network share**.
- The Azure packages are still installed with Astromech for now, although this
  store does not contact Azure. Your runbook's own stages may.

### Try the Azure stores on Azurite

[Azurite](https://github.com/Azure/Azurite) is Microsoft's local storage
emulator. Use it to try Azure Tables and Blob on your own computer, with no Azure
account. If you only want to try Astromech, the [quick start](#2-quick-start) is
simpler.

**Step 1. Start Azurite** in a folder of its own:

```bash
npm install -g azurite
azurite --silent --location ./azurite-data
```

The Table service listens on `127.0.0.1:10002` and Blob on `127.0.0.1:10000`.

**Step 2. Point Astromech at it.** From the repository folder, in the same shell
you run `astromech` from:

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

The account key is Azurite's public development key, the same on every machine,
not a secret. A connection string is for a local emulator only: Astromech
refuses one unless every endpoint it names is on this machine (`127.0.0.1`,
`localhost` or `::1`) and it names `TableEndpoint` (and `BlobEndpoint` with the
blob audit store), so an account key is never sent to Azure. In Azure, use
`--table-endpoint` and sign in with an identity. `ASTROMECH_AUDIT_STORE=file` keeps the audit trail in
`astromech-audit.jsonl` in the current folder.

**Step 3. Run a sample.** Follow the [quick start](#run-it-from-the-command-line) from its
step 2, in this shell. Skip its step 1: `ASTROMECH_STORE` must not be set to `sqlite`.

### The panel

The panel is a page in your browser that runs a runbook, or a
[set of them](#runbook-sets). It works on this computer only, and keeps its
history in [the SQLite store](#the-sqlite-store).

![The panel, waiting for approval before the last stage of a pretend region failover](../assets/panel.webp)

| I want to | Go to |
| --- | --- |
| Open it, or open it again | [Open the panel](#open-the-panel) |
| Run, approve or pause | [Run a runbook](#run-a-runbook) |
| Know what a light or a sound means | [Lights and sounds](#lights-and-sounds) |
| See what a run is doing | [Read the log](#read-the-log) |
| Fix a run that stopped | [When a run stops](#when-a-run-stops) |
| Pick which AI does the work | [The Droid hold](#the-droid-hold) |
| Use a model of my own | [Connecting Qwen and DeepSeek](#connecting-qwen-and-deepseek) |
| Add an AI picker to my own runbook | [Droids in your own runbook](#droids-in-your-own-runbook) |
| Start it without a terminal | [Start it with no terminal](#start-it-with-no-terminal) |
| Look up an option | [Panel options](#panel-options) |

#### Open the panel

From the repository folder:

```bash
astromech ui --runbook samples.cli.hello:runbook
```

If the panel is already running, `astromech ui` with no `--runbook` or `--set` opens
that one. With either, it says so and stops, as the panel may have something else
open. Then you can:

- Open the panel that is running: `astromech ui`
- Close it, and start again: `astromech ui --stop`
- Start another one beside it: add `--port 0`

It finds a panel on the usual port that uses the same `--sqlite-path`.

You can fill the boxes in from the command line. That never starts a run:

```bash
astromech ui --runbook samples.cli.hello:runbook --resource demo --parameter value=off
```

**Closing the panel doesn't stop a run.** Each run is a program of its own, so it
carries on after you press Ctrl+C. To come back to it, open the panel with
`--run-id`. The id is on the page, under what the run is doing.

**The address holds a key.** Anyone with it who can use this computer can start
and approve runs, so keep it to yourself.

- The key changes every time you start the panel.
- The page keeps the key in its own tab and takes it out of the address bar, so
  you can refresh. A duplicate of the tab gets the key too.
- Your browser's history may still hold the link you first opened.
- A new tab, or a tab from before a restart, shows how to connect, unless the
  panel remembers the browser. Open the full link from the window where you
  started Astromech, or run `astromech ui` again.

**Remembering a browser** lets a page sign in without the link. Open the panel
with its link and press **Remember this browser** at the top.

> A remembered browser can start and approve runs. Don't use this on a PC that
> other people use.

- The button shows only at `127.0.0.1` (not `localhost`) with the panel on its
  usual port, 32187.
- **Signing in** happens by itself. A new tab at `http://127.0.0.1:32187/` is
  connected, and a tab from before a restart signs in once and reloads. A press
  that was refused isn't sent again: press it again.
- **Forget this browser** removes it from the browser and from the panel.
- `astromech ui --forget-browsers` forgets every browser, also for a panel that
  is open. It needs no runbook. If you use `--sqlite-path`, give the same one.
- A browser that hasn't signed in for 30 days is forgotten.
- The browser keeps a key that can sign but can't be read out. The panel keeps
  its copy in `panel-browsers.json` beside the SQLite file. Keep that file private.
- Forgetting stops later sign-ins. A tab that is already connected stays
  connected until the panel closes.

**Installing it as an app** gives the panel a window and an icon of its own, in
Chrome or Edge:

1. Open the panel with its link, at its usual port.
2. Press **Remember this browser**, so that the app can sign in by itself. Do
   this first: the app's window has no link with a key.
3. In the same browser, go to `http://127.0.0.1:32187/` and install it from
   there. If the address bar has an install icon, press that. Otherwise use the
   menu:

   - **Chrome:** open the **⋮** menu, then **Cast, save, and share** >
     **Install page as app**.
   - **Edge:** open the **…** menu, then **Apps** > **Install this site as an app**.

**The app doesn't start the panel.** On Windows,
[a desktop icon](#start-it-with-no-terminal) starts it and opens the app. Without
one, run `astromech ui` first. If the panel isn't running, the window says **The
panel isn't running**: start it, then press **Try again**. That page is kept once the browser has opened the connected panel
at `http://127.0.0.1:32187/`.

**If the app says Not connected,** open the panel's full link in an ordinary tab
of the same browser and press **Remember this browser** there. Then close the app
and open it again.

To remove the app:

- **Chrome:** in the app's window, open the **⋮** menu and choose
  **Uninstall Astromech**.
- **Edge:** go to `edge://apps`, open the menu for Astromech and choose
  **Uninstall**.

#### Start it with no terminal

On Windows, an icon on your desktop can start the panel out of sight and open it.
Add `--desktop-icon` to the command you use now, and run it once from the same
folder:

```bash
astromech ui --runbook samples.cli.hello:runbook --desktop-icon
```

From then on, double-click **Astromech** on your desktop.

- It opens the [installed app](#open-the-panel) if there is one and the panel
  remembers a browser. Otherwise it opens your browser, already connected.
- If the panel is already running, it opens that one.
- **Closing the window doesn't stop the panel.** `astromech ui --stop` does, and
  a run that is going carries on. If you use `--sqlite-path`, give the same one.
- **After you update Astromech,** stop the panel, then use the icon again.
- If the panel can't start, a message says why. `panel-start.log`, beside the
  SQLite file, has what it said.
- The icon always uses the panel's usual port, 32187.
- To change what it opens, run the command again with `--desktop-icon`. It
  replaces the icon, and the one that Chrome or Edge puts there for the app.
- The icon holds the options you gave, so don't give it a secret. It doesn't have
  the environment variables you set in a terminal.

**If the app says Not connected,** run `astromech ui --forget-browsers` and use
the icon again. Your browser opens, already connected: press **Remember this
browser** there.

#### Run a runbook

1. **Fill in the boxes** and press **Run**. A runbook that doesn't declare its
   [parameters](#parameters) gets no boxes, except for those you give with
   `--parameter`.
2. **Follow the run.** The stages light up along the top, and the monitor shows
   the log. The panel runs the same `run`, `pause` and `approve` commands you
   would type.
3. **Approve.** At a gate the run stops and shows
   [what you would be approving](#showing-what-a-yes-is-for). Press **Approve**
   to carry on. It records your user name. As with `astromech approve`, that is a
   pause, not proof of who you are.

**To pause,** press **Pause**, the middle button while a stage runs. The stage
finishes, and the run stops before the next one until you choose **Carry on**.

**To run it again,** press **New run**.

**To start a whole set again,** press **New job**, the square switch beside the
[runbook set](#runbook-sets)'s name. It puts every runbook's run away, goes back to
the first and unlocks the Droid hold.

- The old runs are kept.
- The runs you start after it are named `<job id>-<runbook>` and recorded as that
  trip, so `astromech status --set FILE --run-id <job id>` finds them. If you use
  **New run** on one runbook and run it again, that run gets an id of its own.
- It asks first if a runbook finished and the last one hasn't, and it is off while
  a run is going.

#### Lights and sounds

| Part | What it tells you |
| --- | --- |
| **Time** | How long the run has really been working. Waiting for a yes doesn't count |
| **Failed** | The run failed, or you picked a droid that can't be used |
| **Needs you** | The run is waiting for you, or you picked a droid that can't be used |
| Strip of small lights | White, grey and blue, drifting slowly: nothing is running. Faster: a run is going. Red: a run failed. Pulsing amber: a run needs you |
| Round comlink beside the strip | Glows blue and beeps twice when a run needs you. If you can't approve yet, because checks are still running, it beeps again when you can |

The Droid hold makes sounds as it moves too.

**Press the comlink** to mute every sound, and again to turn the sound back on. The
sound is on each time you open or refresh the page, but a browser plays nothing
until you have clicked or typed on the page.

**Runbook sequence** shows for a runbook with no AI agents. It has a bulb for each
stage of every runbook in the set, joined in the order they run.

| Bulb | The stage |
| --- | --- |
| Dark | hasn't started |
| Amber | is running |
| Green | is done |
| Blinking blue | needs your OK |
| Red | failed |
| Cream | was skipped |

One bulb, picked at random each time a set is drawn, has a lens that years of use
have burnt. It lights like the others, and means nothing about its stage. The
sequence is drawn from the runbook's own stages, so there is nothing to set up. A
narrow window leaves it out, since the lights along the top say the same. The panel
sizes itself to fit the window.

**Who used the tokens** takes the same place for a runbook with AI agents, such as
the build team. Pick a set of the other kind and the two change places.

- **Each bar** is one agent's share of the new tokens this job has used: what it
  wrote, and what it read that wasn't in the cache. The bars add up to about 100%, and say
  nothing about the cache.
- **Of all input from cache** is a different number: of everything all the agents
  read, how much came from the cache.
- **The colour** is the same on every bar: green, then yellow once the round has
  used more than 70% of what it may, and red over 90%.
- **At 100%,** code that passes is still accepted. If it is sent back instead, the
  round is over: after Round 1 Build stops and asks you, and after Round 2 it gives
  up.
- **A random pattern** means nothing. The LEDs are lit that way between jobs, and
  until the first token numbers arrive.

#### Read the log

Click the monitor to open [Scomp Trace](#scomp-trace) for the current run in its own
window. It has everything the monitor does: the runbook's own log, and under **Run**
what the command printed, such as warnings, errors and where it crashed.

It follows the panel from one run to the next, at a private address that stops
working when the panel closes. A browser that won't open a window shows the plain log
over the panel.

Each run's log is in a `panel` folder beside the SQLite file. It holds whatever the
runbook prints, so don't share it without looking.

#### When a run stops

| What happened | What to do |
| --- | --- |
| **The run needs a look** (its outcome is unknown), and the stage can be undone | Press **Carry on**. It does that stage again |
| **The run needs a look,** and the stage can't be undone | Check what really happened, then run the command the panel shows |
| **The runbook changed** since the run began | Check the change, then run the command the panel shows |
| **A stage failed after it started** | There is no **Carry on**, because the run would stop there again. Check first, then run the `reopen` command the panel shows, and **Carry on** comes back. See [A stage that failed](#a-stage-that-failed) |

#### The Droid hold

The Droid hold picks which AI does the work, for a runbook that uses one. Pick before
you press **Run**.

| Droid | AI |
| --- | --- |
| **CC-2** | Claude Code |
| **C0-DX** | Codex |
| **GR-0K** | [Grok](#grok) |
| **GM-N1** | [Gemini](#gemini) |
| **C0-PLT** | [Copilot](#github-copilot-cli-and-fusion) |
| **5P-LC** | Splice, which can have a different AI for each role |
| **QW-3N** | Qwen, on a model you have somewhere. [Connect it](#connecting-qwen-and-deepseek) first |
| **DP-S3k** | DeepSeek, on a model you have somewhere. [Connect it](#connecting-qwen-and-deepseek) first |

**Pick a droid.** The two keys swap between the droids you used last, and the **Droid
Bay** latch brings out the rest. With the keyboard, use Tab and the arrow keys, Space
or Enter to pick, and Escape to put the bay away. During a run the latch says
**Locked**.

**See its models.** Point at a key or the medallion, or reach it with the keyboard,
and a hologram shows which model that droid uses for each role, with any you have
changed. Escape turns it off.

**Change its models.** Press the medallion to choose the
[model and effort of each role](#each-roles-model). Press a role, then its model.

- You see the newest of each model, and **Older versions** has the rest.
- The words under the hold count what you changed, and **Back to usual** undoes it.
- Each droid keeps its own choices. They are saved as you make them, in
  `droid-crews.json` beside the SQLite file, so they are there the next time you open
  the panel. A crew that a runbook set gives comes first.
- You can't press it during a run, or in a later runbook such as Build, but pointing
  at it still shows who has each role.
- The lists come from the AIs' own tools, or from the endpoint for Qwen and DeepSeek,
  which uses no tokens. Claude Code can't list its models, so those come with
  Astromech.

**If a droid can't be used,** because its tool isn't installed or is signed out, or it
isn't connected, **Run** stays off while it is picked. **Failed** and **Needs you**
light, a sound plays, and the small monitor says these aren't the droids you're looking
for, and why. The hologram and the words under the hold say what to do. Sign in, come
back to the window, and it looks again. It asks the tools themselves, which uses no
tokens. If one gives no answer, because you are offline, say, the panel says nothing and
Plan finds out.

**The bars are your own limits** with the AI you picked, for the last 5 hours and for the
week, and each light is 5%.

- If the AI's tool gives only one of them, there is one bar: not every account has both.
  Grok has one limit, for the week or the month, depending on your plan.
- The panel asks the tool every few minutes, which uses no tokens.
- A limit the panel can't read says "Not available", and so do both if the tool gives
  neither. They always do for Qwen and DeepSeek, as an endpoint doesn't say what is left.

**Splice** (5P-LC) mixes AIs. Its picker has a key for each AI: press a role, then an AI,
then one of its models.

- A role starts on that AI's usual model, and Splice starts from Claude Code's usual crew.
- Only the AIs its roles have can hold **Run** back, and that includes Lens Temper's, even
  with its reviews off.
- It has one bar, for the highest limit of any of them, with its name and how long the
  limit is for. A 5-hour percentage counts five times as much as a weekly or monthly one,
  so 30% of 5 hours comes before 50% of a week. A limit at 90% or more comes before any
  that isn't, and between those the highest wins.

#### Connecting Qwen and DeepSeek

These two work with any endpoint that speaks the OpenAI chat completions API: a server on your
own computer or another on your network, such as Ollama, LM Studio, llama.cpp or vLLM, or a
service on the internet.
Astromech runs the agent itself, so there is nothing else to install.

Press the medallion. **Connection**, over the crew, has a lamp that shows how it is. Until the
droid can be used, the picker opens there.

| Lamp | Says | Meaning |
| --- | --- | --- |
| Green | Connected | It can be used |
| Yellow | Not private | It can be used, but over `http` on your network |
| Red | No key | It can be used, but so can anyone else on your network |
| Red | Not connected, or Pick a model | It can't be used yet. The screen says what to do |
| Blue | Connecting | The endpoint is being asked, as it is each time the picker opens |

**Splice** has no lamp for these. Pick Qwen or DeepSeek itself to see how safe its connection is.

1. Give the **Endpoint**, up to and with its `/v1` if it has one, such as
   `http://localhost:11434/v1`. Give its **Key** if it needs one. Then press **Connect**.
2. It is asked which models it has. With only one, that is it. Otherwise pick one, and it does
   all of the work unless you change a role's. If the endpoint doesn't say, there is a box to
   type their names in.

Astromech has to know how much a model can read at once, or a long job can run out of room. If
the endpoint doesn't say, there is a box for the **Context size**. If it doesn't say which
efforts a model has, the picker shows none and none is asked for. If you know that it has some,
type them in **Efforts**, such as `low, high`.

What an address may be depends on where the model is:

- **On your own computer,** `http` is fine, since nothing leaves it. These requests never go
  through a proxy.
- **On another computer of your network,** `http` works, but somebody who listens in could read
  the key and what is sent. `https`, or an SSH tunnel to `localhost`, stops that. Give the server
  a key, and one you use nowhere else: without it, anyone on the network can use the model.
  If this computer uses a proxy, these requests go through it, unless `NO_PROXY` names the server.
- **On the internet,** only `https` works.

The address itself has to show that it is on your network, as the name isn't looked up. These
do: private IP addresses, Tailscale's (`100.64.0.0/10`), names of one word, and names that end in
`.local`, `.lan`, `.home.arpa`, `.internal` or `.ts.net`. For any other name, use the computer's
IP address or `https`. With `https`, this computer has to trust the server's certificate, so add
one that you made yourself to those it trusts.

If any models were left out, it says under the screen how many the endpoint lists and why. It
also says there if nobody gives the size of the model in use. Being on the list doesn't mean
that your key may use a model: some services list everything to everyone, and only say no when
one is asked for something.

Each agent's part of the log says which model and effort were asked for, which model the
endpoint says is answering, and how many tokens of thinking it reported. What the model thought
is never logged.

The model has to be able to call tools, and some servers need a setting for that: vLLM needs
`--enable-auto-tool-choice` and a `--tool-call-parser`, for one.

The agents get tools to read, search and list the project's files, and the Coder one to change
them. Astromech does each of those things itself, and refuses anything outside the work copy or
in `.git`. There is no tool that runs a command or goes online. What they read is sent to the
endpoint.

What you give is kept in `droid-connections.json` beside the SQLite file, and the key in it is
plain text. On Linux and macOS no other user can read it. On Windows the folder's permissions
decide who can, and that may include the accounts that Codex's sandbox runs its agents under. So
keep the SQLite file in a folder that only you can open. Agents that run as you, such as Grok's,
can still read it.

A key is never shown, and one of 8 letters or more is taken out of any error the endpoint sends.
An empty box keeps the key that is there, but only for the same address. If you change the
address, even from `http` to `https`, type the key again. You can't connect while a run is going.

From the command line, set `ASTROMECH_DROID_CONNECTIONS` to that file for Plan, Build and
Release, and pass `--models Qwen` or `--models DeepSeek` to Plan. The team's limit is in tokens, as with Codex.

#### Droids in your own runbook

A runbook of your own gets these parts too:

- **Droid hold** shows for a [parameter](#parameters) called `models` whose choices
  are any of `ClaudeCode`, `Codex`, `Copilot`, `Grok`, `Gemini`, `Qwen`, `DeepSeek` and
  `Splice`.
- **The hologram** shows each choice's `details`, a
  [`Details`](api-reference.md#details-frozen-dataclass). Without any, it shows the
  name and the description.
- **The model picker** shows if there is a parameter called `crew` too. Each choice's `crew`
  says which roles it has and their usual models, and its `models` is a function that returns
  the ones it could use. The picker fills `crew` in with what was changed, as
  `role=model:effort, ...`, or with a lone comma to change nothing where a variable would
  have filled it. For Splice, give each role in its `crew` an `ai`, the choice its usual model
  is from. The picker then writes `role=ai/model:effort`.
- **What isn't ready** comes from each choice's `check`, a function that returns what is wrong
  and what to do, or `""`. If it can't tell, it should raise. Without one, nothing is checked.
- **The tokens** come from `<run id>.usage.json` in the `--log-folder`:
  `{"agents": {"Plan": 12033}, "read": 68263, "cached": 56624, "limit": 3}`.
  `agents` has each one's new tokens, `cached` is how many of the `read` tokens came
  from the cache, and `limit` is the percentage of its limit used, or `null`.

#### Panel options

| Option | Meaning |
| --- | --- |
| `--resource`, `--parameter`, `--parameters-file` | Fill in the boxes |
| `--run-id` | Open a run that has already started |
| `--set`, `--sets` | Open a [runbook set](#runbook-sets), or say which folder to pick one from |
| `--log-folder` | Where the runbook writes a log of its own, named `<run id>.log`. In [Scomp Trace's layout](#scomp-trace), it shows who said each line, and you can pick one speaker. The page then leaves out Astromech's own stage by stage lines, which the tiles show |
| `--port` | The port to use. If it is taken, the panel doesn't start. Default: 32187, or any free one if another program has that. If [the panel is already running](#open-the-panel) there, a second one doesn't start. `0` means any free one, for a second panel, or for tests that open several: read the address each one prints |
| `--no-browser` | Print the address without opening it |
| `--forget-browsers` | Forget every [remembered browser](#open-the-panel), and stop without opening the panel |
| `--desktop-icon` | Put [an icon on the desktop](#start-it-with-no-terminal) that opens this with no terminal, and stop without opening it. Windows only |
| `--stop` | Close the panel that is running. A run that is going carries on |
| `--store` | Only `sqlite`, which the panel uses without being asked. `azure` is refused |

### Runbook sets

A set is a JSON file that lists runbooks in the order you use them. To try the
sample, from the repository folder:

```bash
astromech ui --sets samples/sets              # pick one on the page
astromech ui --set samples/sets/hello.json    # open one straight away
```

With neither, and no `--runbook`, the page picks from a folder called `sets`.
Loading a set never starts anything.

```json
{
  "name": "Cosmos DB failover",
  "variables": { "Region": "westus" },
  "required": ["Account"],
  "environments": {
    "Test": { "Account": "orders-test" },
    "Prod": { "Account": "orders-prod" }
  },
  "runbooks": [
    {
      "name": "Fail over",
      "runbook": "runbooks.cosmos:failover",
      "resource": "$(Account)",
      "parameters": { "account": "$(Account)", "region": "$(Region)" },
      "browse": { "plan": "../plans" }
    }
  ]
}
```

| In a set | Meaning |
| --- | --- |
| `name` | What the page calls it. Default: the file's name |
| `variables` | Values for the whole set. To share values between sets, use a [variable group](#variable-groups) |
| `environments` | Values for each environment. You pick one on the page before the first run, and it stays until every run is put away with **New run** |
| `required` | Variables that every environment must have a value of its own for. If one is missing, the set doesn't load. A whole-set value doesn't count, so Prod can't quietly use Test's |
| `runbooks` | The runbooks, in order |

| For each runbook | Meaning |
| --- | --- |
| `runbook` | `package.module:name`, as for `--runbook` |
| `name` | What the page calls it |
| `resource`, `parameters` | What its boxes start with |
| `variables` | Values for this runbook only |
| `browse` | Parameters that are files, and the folder each is picked from |
| `labels` | What to call each box, such as `{ "path": "Settings file" }`. `"resource"` is **Acts on** |
| `hide` | Parameters that get no box, like `["python"]`, or `"resource"` to hide **Acts on**. **Show hidden** on the page lists them. The set must give each one a value |
| `show` | A parameter whose file the page shows, such as `{ "parameter": "request" }`. For one value in a JSON file, add its name as `"part"`. If the parameter has a box, it needs a `browse` folder, and only files in there are shown |
| `tick` | An optional parameter to show as a tick box: `{ "parameter": "review", "label": "Review it", "value": "yes" }`. Ticked, the run gets the value; unticked, nothing |
| `link` | What the last web address a stage left is for, such as `"Open pull request"`. The small monitor under **Needs you** shows the Astromech logo during normal running, including when the run resumes after approval, and after success if there is nothing left for you to do. An available page is clickable while the run waits for approval, after success if it leaves work for you, or if the run failed, stopped or paused. Status messages can take the place of the picture or address while the link stays clickable. If the last stage left the address, **Needs you** lights up and the next runbook waits. The picture is taken by the Chrome or Edge on your computer, signed in to nothing, so a private page shows its address or a sign-in page instead |
| `log_folder` | As `--log-folder` |

`$(Name)` puts a variable's value in `resource` or a parameter. The closest value
wins: this runbook, then the environment, then the whole set. What you type in a
box beats them all. A variable with no value stops the run before it starts. The page says
"From Prod" under a box that the environment you picked fills in, and names the
[variable group](#variable-groups) if one did.

`$(Plan.run)` is the id of the run that the set's `Plan` runbook last finished, for
a parameter like `state/$(Plan.run).json`. If its newest run hasn't finished, there is
no value. With environments, only runs started since the panel opened count, so
Prod can't pick up a run from Test.

`$(Plan.fingerprint)` is the last fingerprint (`StageOutput` digest) that run
recorded. Use it to hand on something a person approved: the next runbook can check
that the file it was given is still the one with that fingerprint. It is read from
the audit trail, so changing the file doesn't change it.

Folders are found from where the set's file is.

You can start any runbook. When it finishes, the next one starts by itself, while
the page is open. So when everything it needs comes from the one before, approving
that one starts it. It stops for an approval, a failure or an empty box, and it
leaves a run that still needs you alone. Gate a stage that shouldn't run unasked.

If you close the panel and open it again, the set is where you left it: the runs it
finished are still lit, and nothing starts by itself until you press something. A run
that was for other values isn't shown. Once the last runbook has finished, the set
opens ready to go round again. With environments it always opens empty, because the
panel can't tell which environment a run was for.

Don't put secrets in a set. Its values are plain text, and Astromech keeps a run's
parameters as plain text too.

#### Lens Temper reviews for Plan

The bounded team's Plan runbook can use your local copy of Lens Temper to review
a proposed contract through implementation, test strategy and risk lenses.
The findings and questions appear above the contract for your approval. The review
is advisory, and you decide whether to approve. Enabling it costs three extra AI
reviews, by the AI you picked and with [a model you can set](#each-roles-model). [Lens Temper](https://github.com/540lyle/lens-temper)

Add a `tick` to the Plan entry in your set's `runbooks` list. Set `LensTemperFolder`
to the path of your local Lens Temper folder in your variables or a variable group.

```json
{
  "name": "Plan",
  "runbook": "samples.cli.bounded_team.plan:runbook",
  "tick": {
    "parameter": "lens-temper",
    "label": "Review with Lens Temper",
    "value": "$(LensTemperFolder)"
  }
}
```

Turn on **Review with Lens Temper** in the panel for each run you want reviewed.
When running Plan through a set from the command line, pass
`--parameter lens-temper=yes` to use the folder configured in the set. When running the Plan
runbook directly, pass `--parameter lens-temper=<folder>` with the path to your
folder. Leaving the switch off or the parameter unset or blank skips the reviews.

#### Merging the pull request

Once Release has opened the pull request, you can approve `merge` straight away. You don't
have to wait for the checks on GitHub or Azure DevOps. The run waits for them, looking every
15 seconds, and merges only if they pass and the pull request still holds the commit you
approved. If a check fails, or they take more than two hours, nothing is merged and the run
says why. Nothing is ever merged without your approval.

The run does the waiting, so keep the computer on. If it stops, choose **Carry on**, or give
the `run` command again.

If other pull requests into the same branch are still open, what you read before you approve
names them. It is only a warning: the checks haven't seen the changes together.

#### Each role's model

In the panel, press the droid's medallion. It fills in Plan's `crew` parameter, which changes
the model and the effort of the roles it names. The rest keep their usual ones. To write it
yourself:

```text
coder=gpt-6.2-sol:high, planner=gpt-6.3-astra
```

- **Roles:** `planner`, `coder`, `enforcer`, `code-reviewer`, `release-manager`, and
  `lens-reviewer` for all three Lens Temper reviewers.
- **Effort** is optional: `low`, `medium`, `high`, `xhigh`, `max` or `ultra`. Not every model
  has them all.
- **The names are for the AI you pick,** so change `crew` when you change AI.
- **For Splice,** put the AI first, as in `coder=Codex/gpt-6.2-sol:high`. It is `ClaudeCode`,
  `Codex`, `Grok`, `Gemini`, `Copilot`, `Qwen` or `DeepSeek`. A role you don't name keeps Claude
  Code's usual model.
- **A mixed team has both limits:** Claude Code's part is held to dollars, and the others'
  to tokens. Build stops to ask you at whichever comes first.

To keep your choices in a [variable group](#variable-groups), use a variable in the set. Give
it an empty value in the set's own variables, so a group only needs it to change something:

```json
{
  "variables": { "Crew": "" },
  "runbooks": [
    {
      "name": "Plan",
      "runbook": "samples.cli.bounded_team.plan:runbook",
      "parameters": { "crew": "$(Crew)" }
    }
  ]
}
```

`crew` replaces the twelve parameters in 1.0.0, such as `codex-coder`. A run that still gives
one is refused.

- **Before any AI is used,** the log says which model each role has. The contract you
  approve lists them too, and Build and Release use those.
- **Before its first AI call,** Build checks that AI and those models again, and so does a
  Build that carries on after a stop. If you are signed out it stops at no cost: sign in, and
  run it again.
- **Claude Code** can't list its models. Give a full name, such as `claude-opus-5-6`. A
  misspelled one stops the run when that role starts work.
- **Every other AI:** a model you don't have stops the run at the start. For Qwen and DeepSeek,
  names you typed yourself can't be checked, so a wrong one stops the run when it is first used.
- **Give the Coder a different model from its reviewers.** With the same one they are more
  likely to miss the same things, so the log warns you.
- **Gemini** has the effort in its models' names, so `gemini-4-neon:high` and
  `gemini-4-neon-high` are the same.

#### GitHub Copilot CLI and Fusion

Install GitHub Copilot CLI, sign in with `copilot login`, and pick **C0-PLT** in the Droid
Bay or pass `--models Copilot` to Plan. The Coder starts with GPT-6.1 Sol and the other roles
with GPT-6.2 Sol. Authentication, models and monthly quota come from the CLI's own server;
asking for them uses no AI tokens. Astromech reads no sign-in files or inherited API tokens.

Press the medallion to choose each role's model. When your account advertises them, the
picker also offers **Copilot Fusion Standard**, **High** and **Max**. For example:

```text
coder=fusion-high, code-reviewer=gpt-6.2-sol:high
```

Fusion picks the underlying models and reasoning itself; the separate effort choice does
not apply to it. The selected tier is kept in the approved contract. Fusion is an optional
choice, and its several model calls all count toward the team's token limit. In Splice,
write `coder=Copilot/fusion-high`.

Each role runs a fresh prompt-mode CLI process through the same runner as the other droids.
It gets only file tools; only the Coder can edit. CLI permissions refuse edits outside the
work copy or inside `.git`, and deny commands, web access and memory. Built-in MCP servers
and custom instructions are disabled. Copilot's own settings and hooks still apply; it is
the CLI, rather than an operating-system sandbox, that enforces tool permissions. Its
process tree is ended when the call finishes or reaches its time limit. Scomp Trace has
a separate Copilot CLI stream.

#### Grok

The bounded team can work with Grok, xAI's command line tool. Install it, sign in with
`grok login`, and pick **GR-0K** in the panel or pass `--models Grok` to Plan. An API key in
`XAI_API_KEY` is not used.

- **Before any AI is used,** Plan checks that Grok is installed and signed in, and that you
  have the models the team uses. Grok 4.6 codes, and Grok 4.7 does the rest.
- **What holds the agents** is Grok itself. Each one gets a short list of tools, with no
  commands and no web, and only the Coder can change files, in the work copy. On Windows
  there is no operating-system sandbox behind that. All of them can read any file you can,
  so don't use Grok where that matters.
- **Your own setup is left out:** rules, plugins and servers from Claude Code and Cursor.
  Rules and hooks you keep in Grok's own folder, `~/.grok`, still count, and an MCP server
  you set up there stops the run until you turn it off.
- **The limit is in tokens,** as with Codex, because Grok doesn't say what it cost.

#### Gemini

The bounded team can work with Gemini, through `agy`, Google's Antigravity command line tool.
Install it, sign in with `agy login`, and pick **GM-N1** in the panel or pass
`--models Gemini` to Plan. An API key in `GEMINI_API_KEY` is not used.

- **Before any AI is used,** Plan checks that `agy` is installed and signed in, and that you
  have the models the team uses. Gemini Hydrogen codes, and Gemini Helium does the rest.
  Google's free plan has both.
- **What holds the agents** is `agy` itself. Each one gets a short list of tools, with no
  commands and no web. Only the Coder can change files, and only in the work copy, but not
  in `.git` or `.agents` there. There is no operating-system sandbox behind that. If `agy`
  reports a change anywhere else all the same, the run stops and names the file.
- **They can't search the code.** `agy` no longer has a tool for that, so each agent gets a
  list of the project's files, up to 3,000, and opens those it needs. That suits a small
  project better than a big one.
- **Asking for a file outside the work copy** ends that call. The agent is asked again, and
  that counts as one of the run's unusable answers.
- **Your own setup is left out:** rules, hooks, skills, servers and settings in `~/.gemini`.
  This uses an option that `agy` has but doesn't document for this, so an update could
  change it. `agy` does load hooks from the project's own `.agents` folder, and those can
  run commands, so check them first.
- **The limit is in tokens,** as with Codex, because `agy` doesn't say what it cost. A small
  plan can run out of its own allowance first: watch the bars in the panel.

### Variable groups

A variable group is a named list of values that any set can use, so you keep a
project's repo, branch and folders in one place. A set only says where they go,
such as `"parameters": { "repo": "$(Repo)" }`. Use another group, and the same set
works on another project.

**Active group** on the panel is the group the set uses. Press the red **Library**
button beside it to open the library. It works with or
without a runbook set loaded. Your groups are on the left, and **Search** narrows
them by group name, variable name or value. The chosen group is on the right.

- **Add** one with **New group**. While a set is loaded, it starts with the names
  the set still needs.
- **Change** its name, variables and values in place. **Add a variable** and
  **Remove** add and take away rows.
- **Copy** makes a new group with the same variables and image, under a new name.
  No set uses it yet.
- **Delete group** asks first, and names every set that uses the group.

Nothing is saved until you press **Save**. If you leave a group with unsaved
changes, the page asks first. **Used by** lists every set that uses the group,
by where its file is, and whether that is for everything or for one runbook.

Every group has an ID, a number shown in small text on its page. It stays the
same when you rename the group and is never given to another. Sets don't use it:
they say `$(Name)` as before.

A group can have an **image**: a PNG, JPEG or WebP. The holo pad in the bottom
right shows it as a hologram, or shows the group's name if there is no image. A
small window has no pad. A big picture is made smaller before it is saved.
Astromech keeps its own copy, so you can move or delete the original. Deleting
the group deletes the copy. If Windows animations are off, the hologram stays
still.

While a set is loaded, say what the chosen group is for in it, and press
**Save**:

| For | Meaning |
| --- | --- |
| **Not used** | This set ignores it |
| **Everything** | Every runbook in the set can use it |
| **Only** a runbook | Just that runbook can use it |

A set can use several groups. If a name is in more than one place, the first of
these wins:

1. What you type in a box
2. A group for only this runbook
3. The runbook's own `variables` in the set
4. The environment
5. A group for everything
6. The set's `variables`

Two groups for the same thing can't both set a name. The panel refuses it and says
which name, so you never have to guess which one won.

- **If nothing sets a name,** the page says which one, and the run doesn't start.
- **A run keeps the values it started with.** Changing a group later doesn't change it.
- **What a group is for can't change while the set has a run.** Choose **New run** on
  each runbook first.
- **Don't put passwords or keys in a group.** Values are kept as plain text.
- **Groups are kept in** `variable-groups.json`, beside the SQLite file. It also says
  which sets use them, by where the set's file is. If you move a set, pick its
  groups again. A file from before groups had IDs is still read.
- **Images are kept in** the `variable-group-images` folder beside that file.

#### Groups from the command line

`astromech groups` does what the library on the page does, with the same rules.
It uses the file beside the SQLite store, or the one `--groups-file` names.

```bash
astromech groups list
astromech groups create Website Repo=https://example.com/site Branch=main
astromech groups show Website                  # its values, and the sets that use it
astromech groups set Website Branch=release    # add or change a variable
astromech groups remove Website Branch
astromech groups rename Website Site
astromech groups use Site --set sets/deploy.json --everything
astromech groups use Site --set sets/deploy.json --name Plan   # one runbook
astromech groups use Site --set sets/deploy.json --unused
astromech groups delete Site --even-if-used    # the flag is needed if a set uses it
```

The command line can't tell whether an open panel has a run of the set, so it
doesn't refuse a change for that reason. Images are set on the page.

### Running a set from the command line

```bash
export ASTROMECH_STORE=sqlite
astromech plan --set sets/deploy.json --environment Test       # starts nothing
astromech run --set sets/deploy.json --environment Test --run-id 42
```

`--run-id` names one **trip** through the set. Each runbook's own run is called
`<run id>-<runbook name>`, such as `42-Plan`, and `$(Plan.run)` and
`$(Plan.fingerprint)` come only from this trip's Plan, once it has finished.

`run` goes through the runbooks in order. It stops at an approval, a failure, a
pause, a missing value, or (exit 6) a web address left for a person. Give the
same command again to carry on. Finished runbooks aren't run again, a run that
has begun keeps its values, and the trip keeps its environment.

```bash
astromech status --set sets/deploy.json --run-id 42            # every runbook
astromech approve --set sets/deploy.json --name Apply --run-id 42 --stage swap --by ann
astromech run --set sets/deploy.json --run-id 42               # carries on
```

- `--name Plan` runs or acts on one runbook. `approve`, `pause`, `reopen`,
  `repin` and `audit` need it.
- `--parameter` and `--resource` beat what the set says, as typing in a box does.
  They go to each runbook still to start that takes them, or with `--name` to that
  one alone. A value the set hides can't be changed. A set's tick box is
  `--parameter name=yes`.
- A group is tied to a set by where the set's file is. On another computer, pick
  groups with `--group NAME` or `--group NAME=RUNBOOK`; nothing is saved.

In Azure DevOps, keep the set and the groups file in the repository and name the
groups with `--group`. The runner and approver connections are set up as in the
[pipeline sample](#the-azure-devops-sample):

```yaml
variables:
  ASTROMECH_TABLE_ENDPOINT: https://<account>.table.core.windows.net
  ASTROMECH_GROUPS_FILE: $(Build.SourcesDirectory)/sets/variable-groups.json
  ASTROMECH_CREDENTIAL: azure-pipelines
stages:
- stage: Run
  jobs:
  - job: run
    steps:
    - task: AzureCLI@2
      name: set
      env: { SYSTEM_ACCESSTOKEN: $(System.AccessToken) }
      inputs:
        azureSubscription: runner-connection
        addSpnToEnvironment: true
        scriptType: bash
        scriptLocation: inlineScript
        inlineScript: >
          astromech run --set sets/deploy.json --environment Test
          --run-id $(Build.BuildId) --group Website --wait-ok
# The approval stage then runs, with the approver connection:
#   astromech approve --set sets/deploy.json --name $(runbook) --run-id $(Build.BuildId)
#     --stage $(stage) --by <who approved>
# and a last stage gives the same `run` command again to carry on.
```

`$(runbook)` and `$(stage)` there stand for the first step's output variables.
`runId` stays the trip's id, so it can be passed back as `--run-id`.

### Scomp Trace

`astromech scomp` shows a log in your browser as it is written:

```bash
astromech scomp state/build-1.log    # one log
astromech scomp state                # the newest .log in a folder
```

Every line names its speaker, so you can read them all together or open one
speaker's stream. Warnings and errors are coloured. Scroll up to pause, and
choose **Jump to live** to catch up. Ctrl+C stops Scomp Trace, not the run.

It reads logs in the layout CMTrace uses. Astromech does not write one by
itself: a runbook's own code has to, one line per entry:

```text
<![LOG[Checking the region]LOG]!><time="10:15:32.007+480" date="12-22-2026" component="Checker" context="" type="1" thread="1" file="">
```

`component` is the speaker. `type` is 1 for information, 2 for a warning and 3
for an error. A line in any other layout is still shown, under "Unknown".

It only reads, and other computers can't reach it. Other people signed in to
this computer could, while it is running.

| Option | Meaning |
| --- | --- |
| `--port` | The port to use. Default: any free one |
| `--no-browser` | Print the address without opening it |

### Showing what a yes is for

A gated stage can show something to read first, such as a plan or a pull request.
Give its handler a `for_approval` method that returns the text:

```python
def for_approval(self, ctx: StageContext) -> str:
    return Path(ctx.parameters["plan"]).read_text(encoding="utf-8")
```

`astromech status` prints it while the run waits, and the panel shows it above the
parameters. The panel takes a yes only for the text you were shown: if the text
changes, you have to read it again, and if it can't be read, **Approve** stays
off. `astromech approve` doesn't check this.

### Asking only when it's needed

Some gated stages often have nothing to approve, such as one that allows more tries
when the first ones fail. Give the handler an `approval_needed` method:

```python
def approval_needed(self, ctx: StageContext) -> bool:
    return tries_failed(ctx.parameters["file"])
```

If it returns `False`, the stage is passed over: nobody is asked, and `act` isn't
called. Anything else asks for a yes, and so does an error. It should only read.

### Sharing a light on the panel

Stages that do the same job again can share one light, so a runbook with several
tries doesn't fill the panel:

```python
Stage("code-1", light="code", light_says="Round 1")
Stage("code-2", light="code", light_says="Round 1")
Stage("code-3", light="code", light_says="Round 2")
```

The light shows the latest of them that has begun, with its words underneath. When a
stage with new words begins, every shared light starts again with those words. A gated
stage can share a light too: it shows there while it waits for its approval. If a
stage turns the work down, it can call `ctx.record_output(StageOutput(sent_back=True))`,
and its light goes dark and says "Sent back". The command line still lists every stage.

### Pausing a run

`astromech pause` asks a run that is going to stop before its next stage:

```bash
astromech pause --runbook samples.cli.hello:runbook --run-id 42
```

The stage that is going always finishes, so nothing is left half done. Then the
run ends `paused` (exit 6), and running the same run id again carries on. If the
next stage needs a yes, the run stops there and waits for that instead.
`--cancel` takes it back while the run is still going. `--by` says who asked, and
goes in the audit trail when the run stops.

### Exit codes

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Done (for `approve`, `reopen`, `repin` and `plan`: the command did what it said) | Nothing |
| 1 | Failed. The reason is printed and saved. (`audit`: chain broken or empty) | Fix the cause. If `status` shows the stage as `FAILED`, [reopen it](#a-stage-that-failed). Then run the same run id again |
| 2 | Waiting for approval (`--wait-ok` makes this 0) | `approve`, then `run` again |
| 3 | Needs a look: outcome unknown, the worker stopped part way, or an unexpected error | Check the real system; see [Troubleshooting](#8-troubleshooting) |
| 4 | Busy: another run holds the resource's lease. Nothing was done | Wait, then try again |
| 5 | The runbook's code changed since the run began. Nothing was done | Put the old code back, or `repin` |
| 6 | Paused: someone [asked it to](#pausing-a-run), or Azure is still working on a step and this run has waited as long as it may. Nothing is wrong | Run the same run id again to carry on |
| 64 | Bad request: unknown runbook, run or stage, a missing setting, or a set value that is missing | Read the message and fix the command |

#### A stage that failed

What to do after exit 1 depends on whether the stage started. The command says which
it is, and `status` shows it too:

- **Nothing was started** (`status` shows "about to start" or "not started"). Fix the
  cause, then run the same run id again.
- **The stage is `FAILED`.** It may have changed something, so running again stops
  there without trying it. Check the real system and fix the cause. Then reopen the
  stage and run the same run id again:

```bash
astromech reopen --run-id 42 --stage apply --by ann --reason "quota raised, nothing changed"
```

A stage that can't be undone also needs `--confirm-irreversible`. The reason goes in
the audit trail.

With `--set`, `run` also ends 6 when a runbook finishes and leaves a web address
for a person; give the command again to go on.

### Azure DevOps output

Inside Azure DevOps (`TF_BUILD=True`, or `--log-format azure-devops`):

- Errors and warnings appear on the run summary.
- Each stage's output is a collapsible group; finish lines are sections; a
  failure is a red error line straight away.
- The step's progress shows stages done out of the total (`task.setprogress`).
- The step sets these **output variables**:

| Variable | Value |
| --- | --- |
| `outcome` | `succeeded`, `failed`, `waiting-for-approval`, `indeterminate`, `busy`, `runbook-changed`, `paused`, `bad-request`, or the command's own outcome (`approved`, `reopened`, `repinned`, `plan`...) |
| `exitCode` | The exit code |
| `stage` | The stage the run stopped on, if any |
| `runId` | The run id (with `--set`, the trip's: what you gave as `--run-id`) |
| `runbook` | With `--set`: the runbook the trip is at |
| `runbookRunId` | With `--set`: that runbook's own run id |
| `auditHeadHash` | Set by `audit` when the chain is intact |

Reference them from a later stage as
`dependencies.<stage>.outputs['<job>.<step name>.outcome']`.

`--result-file result.json` saves the full result as JSON. `--json` prints only
that JSON, with no progress lines.

## 5. Use the Azure CLI safely: the az guard

The machine you develop on may have `az` signed in to a work account. A script
stage that calls `az` would then act on work Azure. The az guard stops that.

**Check before a run:**

```bash
python -m astromech.azguard
```

It prints `allowed: <user> ... in tenant <id>` and exits 0, or
`REFUSED: <reason>` and exits 1. It only runs `az account show`, which reads
az's local sign-in cache. It does not call Azure or change your sign-in.

**Turn it on for your stages** with `needs_az=True` on every `ScriptStage` whose
script or check calls `az`. Every az sample in this repo does this.

**What it refuses** (the first match wins):

1. az is missing, not signed in, or prints something unreadable.
2. The Microsoft corporate tenant, always, plus any tenant in
   `ASTROMECH_AZ_BLOCK_TENANTS`.
3. A user name ending in `@microsoft.com`, always, plus any domain in
   `ASTROMECH_AZ_BLOCK_DOMAINS`.
4. When `ASTROMECH_AZ_ALLOW_TENANTS` is set: any tenant not on it.

Lists are separated by commas, spaces or semicolons. The environment can only
add to the block lists; it cannot remove the built-in entries.

A refused stage fails as "safe to re-run". **To use a personal account without
signing the work one out**, give az its own folder, sign in there, and run again:

```powershell
$env:AZURE_CONFIG_DIR = "$HOME\.azure-personal"
az login --tenant <personal tenant>
python -m astromech.azguard
```

The guard checks whichever `AZURE_CONFIG_DIR` the script will get.

## 6. Choose an audit store

Every step writes an audit record. Each record carries the hash of the one
before it, so `astromech audit` can show a record that was changed or removed.

| Store | Flag | Use it for | Write-once? |
| --- | --- | --- | --- |
| Blob (default) | `--audit-store blob` | Everyday use: a trail storage itself refuses to change | Yes, with a retention policy |
| Table | `--audit-store table` | Where you can't set a retention policy | No: anyone with write access can edit a row, the runner included. The hash chain shows a careless edit, not one that recomputes every hash |
| File | `--audit-store file` | Trying things out | No |

Table and file trails can be edited, so a run that uses one says so in a
warning every time. The PowerShell module defaults to blob too.

**Blob store.** Each run's trail is one append blob in a container that has a
time-based retention policy with protected append writes. Records can be added;
nothing written can be changed or deleted until the retention period ends.
Astromech refuses to write to a container without such a policy
(`--audit-allow-mutable` turns that off for an emulator). Setting the policy is
a one-time step in Azure; see
[Write-once audit container](core-spine-components.md#write-once-audit-container).
For Azurite, add `BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;` to the
connection string and pass `--audit-allow-mutable`.

**Whatever the store**, keep the `auditHeadHash` that `astromech audit` prints in
the pipeline log. It is a copy outside the storage account that proves nothing
was cut off the end.

If an audit write fails, the run stops with exit 3 and says so. On the next run
of the same run id, the Runner writes any missing record (marked "recorded
late") before it goes on. Nothing is acted on twice.

## 7. Call it from a pipeline or any other tool

Astromech is a command, so anything that can run a command can drive it:
Azure DevOps, GitHub Actions, Jenkins, GitLab, a scheduler, an Azure
deploymentScript, or a person at a terminal. Every caller follows the same
loop:

1. `astromech run` with a run id. Use your tool's id for one pipeline run
   (`$(Build.BuildId)`, `github.run_id`), so a rerun resumes the same run.
2. On exit **2**, wait for a person's approval in your tool, then
   `astromech approve` as the **approver** identity, and run again.
3. On exit **6**, run again with the same run id. Nothing is wrong.
4. Any other code ends the pipeline.

[Calling Astromech from any tool](calling-astromech.md) gives the full
contract: parameters, the run id, how the approver is passed in, exit codes and
results. These samples follow it:

| Caller | Sample | Signs in with |
| --- | --- | --- |
| Azure DevOps | [azure-pipelines.yml](../samples/pipelines/azure-pipelines.yml) (below) | `--credential azure-pipelines` |
| GitHub Actions | [astromech-cli.yml](../samples/github-actions/astromech-cli.yml) ([guide](../samples/github-actions/README.md)) | `--credential github-actions` |
| Azure deploymentScript (Bicep, ARM JSON or Terraform) | [Cosmos DB failover](../samples/deployment-script/README.md) | the script's user-assigned managed identity; the approver, `--credential azure-pipelines` |

The GitHub Actions workflow works the same way as the Azure DevOps one below.
Its approve job targets a GitHub environment with required reviewers, and the
approver identity has a federated credential for that environment only.

### The Azure DevOps sample

How it works:

1. **Stage `Run`** runs `astromech run --wait-ok` with the runner service
   connection. It does every stage up to the first gate.
2. **Stage `Approve`** runs only if `outcome` is `waiting-for-approval`. Its
   deployment job targets the `astromech-approvals` environment, so it waits for
   a person to approve in ADO.
3. It then looks up who approved this build in the ADO approvals API, and runs
   `astromech approve --by <approver> --evidence <build URL>` under the
   **approver** service connection. If it finds no approver, it fails; it never
   records a guess.
4. It runs `astromech run` again under the runner connection, then `status` and
   `audit`.

**Set up before you use it:**

1. Make two Azure Resource Manager service connections with workload identity
   federation: `astromech-wif` (runner) and `astromech-approver-wif` (approver).
2. Create the tables once. Astromech can't when its grants are scoped to single
   tables.
3. Grant each role on one table only (`.../tableServices/default/tables/<name>`):

   | Identity | `astromech` table | `astromechapprovals` table |
   | --- | --- | --- |
   | Runner | Storage Table Data Contributor | Storage Table Data Reader |
   | Approver | Storage Table Data Reader | Storage Table Data Contributor |

   Don't give either identity a Table role on the whole account.
4. For the blob audit store (the sample's default), set the retention policy on
   the container and give **both** identities Storage Blob Data Contributor on it.
5. Make an environment named `astromech-approvals` with an Approvals check, and
   add the same check to the `astromech-approver-wif` service connection.
6. Set `ASTROMECH_RUNBOOK` and `ASTROMECH_TABLE_ENDPOINT` in the YAML.

The run id is `$(Build.BuildId)`, so re-running a failed job resumes the same
run. The sample handles one gate; a runbook with more gates needs one approval
stage per gate.

## 8. Troubleshooting

| You see | What it means | What to do |
| --- | --- | --- |
| Exit 1 | A stage failed. The reason is printed | Fix the cause. Reopen the stage if it is `FAILED`, then `run` again: see [A stage that failed](#a-stage-that-failed) |
| Exit 2 | Waiting for approval | `astromech approve`, then `run` again |
| Exit 3, "outcome unknown" | A stage started and never reported back | Check the real system. If nothing changed: `astromech reopen --stage <s> --by <you> --reason "..."` (add `--confirm-irreversible` for an irreversible stage), then `run` |
| Exit 3, "Azure is not working on it now, and the change is not there" | A stage was started, the resource is idle and unchanged. The request was refused or never arrived | Check the real system, then `astromech reopen ... --confirm-irreversible` and `run` to send it again |
| Exit 6 | Azure is still working on a step | Run the same run id again; it carries on waiting |
| Exit 3, "audit write failed" | The audit store was unreachable | Fix the store, run the same run id again |
| Exit 3, "error, nothing more was done" | Sign-in, network or a bug | Run with `-v` to see more, fix, run again |
| Exit 4 | Another run holds the resource | Wait for it. `status` says whether a worker holds the lease |
| `status` says "marked running but no worker holds the lease" | The worker stopped part way | Run the same run id again to resume |
| Exit 5 | Code or scripts changed since the run began | Put the old code back, or have an approver `repin` |
| Exit 64, `say where the state lives` | No storage set | Set `ASTROMECH_TABLE_ENDPOINT` or a connection string |
| Exit 64, `a connection string is for a local emulator only` | The connection string names an Azure endpoint, or leaves out `TableEndpoint` / `BlobEndpoint` | In Azure use `--table-endpoint` and an identity; for Azurite name each endpoint as `http://127.0.0.1:...` |
| Exit 64, `cannot import runbook module` | Wrong `--runbook`, or wrong folder | Run from the folder that holds the package |
| `--input is now --parameter` | Inputs are now called parameters everywhere | Use `--parameter` and `--parameters-file`. In a set, use `"parameters"` and, in `show` and `tick`, `"parameter"`. In a runbook's code, `Parameter`, `parameters=`, `ctx.parameters` and `from_parameter`. In a script, `ASTROMECH_PARAMETER_<NAME>`: Astromech can't warn you about an old name there |
| `must all differ` | Two stores share a table name | Give state, approvals and audit their own tables |
| `the azure-pipelines credential needs these environment variables` | Not in an `AzureCLI@2` task, or `SYSTEM_ACCESSTOKEN` not mapped | Use `AzureCLI@2` and map `SYSTEM_ACCESSTOKEN` |
| `Astromech will not run az work on this account` | The az guard refused a work or blocked account | Use a personal account ([section 5](#5-use-the-azure-cli-safely-the-az-guard)) and run again |
| `... was not found on PATH (or set ASTROMECH_SHELL_...)` | An interpreter is missing | Install it, or set the override to its absolute path |
| Blob audit refuses the container | No retention policy on the container | Set the policy, or `--audit-allow-mutable` on an emulator only |

---

# Part 2: Astromech.Automation

A PowerShell 7 module that runs inside Azure Automation and adds the safety
layer Automation lacks.

| Automation gap | What the module adds |
| --- | --- |
| No approval gates | A gated stage stops the job with `waiting-for-approval`. Approvals sit in a table the runbook's identity can only read |
| No checkpoints in PowerShell 7 | A ledger. A new job with the same run id skips finished stages and never repeats an irreversible one |
| Jobs stopped at 3 hours | A time budget stops the job cleanly between stages (`paused`). The next job carries on |
| A job can die while Azure works on a slow change | The stage saves Azure's operation URL. The next job asks it, waits, and never sends the change twice |
| No "one job at a time on this resource" | A lease per resource, with a fencing token that shuts out a stale job |
| Logs kept 30 days, editable | A hash-chained audit in a write-once append blob |
| PowerShell 7 runbooks can't be signed | A version pin. A run refuses changed code until an approver accepts it |

## Built for the Automation sandbox

| Sandbox behavior | How the module handles it |
| --- | --- |
| A background heartbeat may not run | The lease is stretched to cover each stage's `-MaxMinutes` before the stage starts, so the heartbeat is a bonus. If the lease can't be stretched, the job ends `paused` and starts nothing |
| A job may not be able to read its own runbook file | Stage script blocks are hashed from memory for the pin; the file is hashed too when readable |
| No warning before the 3-hour stop | The job stops between stages at 2h45m by default |

## 1. Install

**You need:** PowerShell 7.4 or later. The module needs no other module.
Storage is reached over REST, and sign-in uses the Automation managed identity
endpoint (`IDENTITY_ENDPOINT`). That endpoint only exists inside Azure, so on
a laptop the module can never pick up your own Azure sign-in by accident.

**In Azure Automation**, zip the `automation/Astromech.Automation` folder and
upload the zip as a module to a Runtime Environment with PowerShell 7.4 or
later. Runbooks then call `Import-Module Astromech.Automation`.

**On your own machine**, import it from the repo:

```powershell
Import-Module ./automation/Astromech.Automation
Get-Command -Module Astromech.Automation      # the 15 commands
```

**To run the tests** (Pester):

```powershell
Invoke-Pester -Path automation/tests
```

The Azurite tests are skipped when Azurite isn't running; the interop tests use
the repo's `.venv` Python when it exists.

## 2. Try it on Azurite

With Azurite running ([Part 1](#try-the-azure-stores-on-azurite)), save this as
`try.ps1` and run it with `pwsh -File try.ps1` from the repo root. It runs
entirely on your machine.

```powershell
Import-Module ./automation/Astromech.Automation

# Azurite's well-known account. -AllowMutableAudit because Azurite has no
# retention policy on the audit container.
$ctx = New-AstroContext -UseDevelopmentStorage -AllowMutableAudit
Initialize-AstroStorage -Context $ctx

# A stand-in for a real setting. (In one process for the demo; in Azure each
# Invoke-AstroRunbook below would be a separate job.)
$script:setting = 'off'

$runbook = New-AstroRunbook -Name 'try-local' -Stages @(
    New-AstroStage -Id 'look' -ReadOnly -Act { "setting is $script:setting" }
    New-AstroStage -Id 'apply' -Gated -Irreversible `
        -Observe { $script:setting } `
        -Desired { $args[0].Parameters['value'] } `
        -Act     { $script:setting = $args[0].Parameters['value'] }
)

$id = "local-$(Get-Random)"

# Job 1: runs 'look', stops at the gate.
Invoke-AstroRunbook -Runbook $runbook -RunId $id -ResourceId 'demo' -Parameters @{ value = 'on' } -Context $ctx

# The approver records the approval.
Approve-AstroStage -Context $ctx -Runbook $runbook -RunId $id -StageId 'apply' -By 'alice' -Evidence 'CHG-1' | Out-Null

# Job 2: same run id. 'look' is skipped, 'apply' runs.
Invoke-AstroRunbook -Runbook $runbook -RunId $id -ResourceId 'demo' -Parameters @{ value = 'on' } -Context $ctx

Get-AstroRunStatus -Context $ctx -Runbook $runbook -RunId $id
(Test-AstroAudit -Context $ctx -Runbook $runbook -RunId $id).Ok   # True
```

You'll see one line per stage, then a summary line per job:

```
[1/2] look started
setting is off
[1/2] look completed in 0.2s
[2/2] apply waiting for approval
ASTROMECH_SUMMARY {"astromech":"summary",...,"outcome":"waiting-for-approval",...,"stage":"apply",...}
[1/2] look skipped (already done)
[2/2] apply started
[2/2] apply completed in 0.2s
ASTROMECH_SUMMARY {"astromech":"summary",...,"outcome":"succeeded",...}
```

## 3. Write a runbook

A runbook is an ordinary Automation runbook that imports the module, declares
stages, and calls `Invoke-AstroRunbook`:

```powershell
param([string]$RunId, [string]$ResourceId, [string]$Value, [string]$StorageAccount)

Import-Module Astromech.Automation
Connect-AzAccount -Identity | Out-Null      # for the Az cmdlets your stages use

$runbook = New-AstroRunbook -Name 'tag-group' -Version '1.0.0' -Stages @(
    New-AstroStage -Id 'show' -ReadOnly -Act { Get-AzResourceGroup -Id $ResourceId }
    New-AstroStage -Id 'tag' -Gated -Irreversible -MaxMinutes 10 `
        -Observe { [string](Get-AzTag -ResourceId $ResourceId).Properties.TagsProperty['env'] } `
        -Desired { $Value } `
        -Act     { Update-AzTag -ResourceId $ResourceId -Tag @{ env = $Value } -Operation Merge | Out-Null }
)

Invoke-AstroRunbook -Runbook $runbook -RunId $RunId -ResourceId $ResourceId `
    -Parameters @{ value = $Value } -Context (New-AstroContext -StorageAccount $StorageAccount)
```

A full, commented copy is
[samples/automation/tag-resource-group/Tag-ResourceGroup.ps1](../samples/automation/tag-resource-group/Tag-ResourceGroup.ps1).

### `New-AstroStage`

| Parameter | Meaning |
| --- | --- |
| `-Id` | Lowercase letters, digits and `-`, up to 63 characters |
| `-Act` | Does the work. Required |
| `-Observe` | Reports the current state as text |
| `-Desired` | The text `-Observe` should report when done: a script block or a string. Needs `-Observe` |
| `-Busy` | Returns `$true` while the resource is mid-change. Read-only. See [slow Azure changes](#slow-azure-changes-in-automation) below |
| `-Gated` | Needs an approval before it runs |
| `-ReadOnly` | Changes nothing |
| `-Irreversible` | Once started, never started again by itself |
| `-Reversibility` | Or name it: `reversible`, `read-only`, `soft-gate`, `irreversible`, `point-of-no-return` |
| `-MaxMinutes` | The longest the stage may take, 1 to 170. Default 15. Sets the lease and the time-budget check |

With no reversibility switch, a stage is reversible. Give `-Observe` and
`-Desired` whenever you can: a stage already done is then skipped, and the
result is checked after `-Act`. Without them, the stage runs at most once.

Each script block gets one argument (`$args[0]`) with `RunbookId`, `RunId`,
`ResourceId`, `StageId`, `Parameters`, `FencingToken`, and `EnsureLease()` to
re-check the lease inside a long `-Act`.

### Slow Azure changes in Automation

Some changes (a Cosmos DB failover) answer "202 Accepted" at once and then work for a long time. Don't
wait inside `-Act`. Send the request, save Azure's operation URL, and return:

```powershell
New-AstroStage -Id 'failover' -Gated -Irreversible -MaxMinutes 125 `
    -Observe { Get-WriteRegion } -Desired { $target } `
    -Busy    { (Get-CosmosAccount).provisioningState -ne 'Succeeded' } `
    -Act {
        $response = Invoke-AzRestMethod -Method POST -Path $path -Payload $body
        if ($response.StatusCode -eq 202) {
            # Save where to ask about it, the moment Azure accepts.
            Save-AstroOperation -Url $response.Headers.GetValues('Azure-AsyncOperation')[0]
        }
    }
```

Astromech then does the waiting. It asks the saved URL every `-PollSeconds`
(a `New-AstroContext` setting, default 30) until Azure finishes, then checks
`-Observe` against `-Desired`.

| What it finds | What happens |
| --- | --- |
| Azure is still working | It waits. At the stage's `-MaxMinutes` the job ends `paused`; the next job (same run id) reads the saved URL and waits on |
| Azure can't be asked just now (throttled, a dropped connection) | It asks again. Once the URL has said Azure is working, only a clear answer from it ends the wait. If the URL can't be asked three times running, `-Busy` decides. Without it, the stage completes if `-Observe` shows `-Desired`; otherwise `indeterminate`, and the next job asks again |
| There is no URL, and `-Busy` fails after it has said `$true` | It asks again. Three failures running end the wait as `indeterminate` |
| Azure no longer has the operation (it keeps them only for a while) | `-Busy` and `-Observe` decide |
| Azure says succeeded, or the resource has settled and `-Observe` shows `-Desired` | The stage completes |
| Azure says failed | The stage fails, with Azure's reason |
| Nothing is in flight and the change is not there | `indeterminate`. It was refused or never arrived, and nothing can tell which, so a person decides |

`-Busy` is the fallback for when there is no URL: Azure gave none, or the job
died in the instant between Azure accepting and the URL being saved. It
returns `$true` while the resource is mid-change and `$false` once it has
settled, and it must only read. An irreversible stage's request is never sent
twice in any of these cases; a reversible stage's is sent again only once
nothing seems to be in flight and the change is not there. The URL stays in the
ledger; it is not written to the job log or the audit trail.

### Stages in other languages

A stage's own blocks are PowerShell 7, but a
stage can run code in any language Azure Automation runs, in one of two ways:

| | `New-AstroRunbookStage` | `New-AstroScriptStage` |
| --- | --- | --- |
| Runs | A runbook in the Automation account, as its own job | A script file, as a process |
| Languages | Any runbook type: PowerShell 7.x or 5.1, Python 3, PowerShell Workflow, graphical | Python, PowerShell 7, Windows PowerShell 5.1, Bash, C# |
| Where | In Azure, or on a Hybrid Worker group (`-RunOn`) | A Hybrid Worker (or your own machine) with the interpreter installed |
| CLI twin | `AutomationRunbookStage` | `ScriptStage` |

```powershell
# A Python 3 runbook, started as its own job, gated and irreversible.
New-AstroRunbookStage -Id 'rotate' -Gated -Irreversible -Runbook 'Rotate-Key-Py' `
    -AutomationAccountId $accountId -MaxMinutes 60

# A Python script on the Hybrid Worker this job runs on.
New-AstroScriptStage -Id 'apply' -Gated -Irreversible -Shell python `
    -Script 'scripts/set_key.py' -Arguments 'setting' `
    -Check 'scripts/get_key.py' -Want { $args[0].Parameters['value'] }
```

`New-AstroRunbookStage` takes `-Id`, the policy switches, `-Observe`,
`-Desired` and `-MaxMinutes` as `New-AstroStage` does (it builds its own
`-Act`, and `-MaxMinutes` defaults to 60 here), plus:

| Parameter | Meaning |
| --- | --- |
| `-Runbook` | The child runbook's name |
| `-AutomationAccountId` | The account's resource id. Default: `ASTROMECH_AUTOMATION_ACCOUNT_ID` |
| `-Parameters` | The child's parameters: text, a number, `$true`/`$false`, or a script block given the stage context (`{ $args[0].Parameters['vault'] }`). Sent as text |
| `-RunOn` | A Hybrid Worker group for the child job. Default: in Azure |
| `-ResourceManagerHost` | Only for a sovereign cloud |

It names the job (a GUID) and saves the name in the ledger before it creates
the job, so the job is started at most once per attempt. The job then runs on
its own:

| The child job | What happens |
| --- | --- |
| Still running at the stage's `-MaxMinutes` | The job ends `paused`. The child keeps running; the next job (same run id) waits for the same child job, so the parent's three-hour limit never cuts the wait short |
| `Completed` | `-Observe` (if given) has the last word, as for every stage |
| `Failed` or `Stopped` | The stage fails, with the job's exception. Azure stops a child in a cloud sandbox at three hours; run a longer child on a Hybrid Worker group, which has no such limit |
| `Suspended`, `Blocked` or `Disconnected` | `indeterminate`: resume or stop it in the account, then run the same run id |
| Azure refused to create it | The stage fails as "safe to run again": no job exists |
| Not known whether the create landed | The name stays saved. A reversible stage creates the job under that name next time if Azure has none; an irreversible one waits for a person |

The managed identity needs to create and read jobs in the account; the
built-in Automation Job Operator role covers both. The child's name, account,
`-RunOn` and parameters are part of the pin. The child runbook's own code lives
in the account and is not. Python runbooks read positional arguments
(`sys.argv`), not named parameters.

`New-AstroScriptStage` follows the CLI's `ScriptStage` rules exactly: exit 0
means done; a missing interpreter or an edited script means nothing ran
("safe to run again"); a script past `-TimeoutSeconds` (default: the stage's
`-MaxMinutes`) is stopped, with everything it started, and its outcome is
unknown; parameters arrive as
`ASTROMECH_PARAMETER_<NAME>` environment variables; output streams to the job log
with secret-looking strings masked. `-Check` and `-Want` work like `check` and
`want`, and `-BusyCheck` like `busy_check`. `-Arguments`, `-Environment` (a
hashtable, not for secrets) and `-WorkingDirectory` match `args`, `env` and
`cwd`. The same pipeline tokens are held back from the script, unless named in
`-Environment`. It takes the same policy switches and `-MaxMinutes` as
`New-AstroStage`. Each file is pinned with the
runbook and hashed again right before it runs. `-Shell` is `python`, `pwsh`,
`powershell`, `bash` or `dotnet`; set `ASTROMECH_SHELL_<NAME>` to an absolute
path to pin an interpreter down. A cloud sandbox job cannot use it: it gets
only the runbook file, and has no Python, Bash or .NET.

### Failing on purpose

By default an error in `-Act` means "outcome unknown", so an irreversible stage
waits for a person. That includes an error that did not stop the script, which
is how most cmdlets report a refusal. Such an error is noticed once `-Act`
returns, so the lines after it still run. To stop at the first one, begin the
block with `$ErrorActionPreference = 'Stop'`; commands from some modules ignore
that, so give those `-ErrorAction Stop`. If an error is expected, handle it:
use `try`/`catch` or `-ErrorAction SilentlyContinue`.

The same goes for `-Observe`, `-Desired` and `-Busy`: an error there means the
question could not be answered, so nothing is decided on it. If "not found" is one
of the answers, don't use `-ErrorAction SilentlyContinue`: it also hides "could not
ask" (throttled, not allowed), which would then be read as "not found". List and
filter instead. A list leaves out what the identity may not see, so make sure it
can read the resource:

```powershell
-Observe { if (Get-AzResourceGroup | Where-Object ResourceGroupName -eq $name) { 'there' } else { 'gone' } }
```

Programs such as `az` are different. What they write to stderr is shown as a
warning and does not count as an error, and neither does their exit code. Check
it yourself: `if ($LASTEXITCODE -ne 0) { throw 'az failed' }`.

When you know better, say so:

```powershell
Stop-AstroStage -NotStarted 'throttled, nothing was sent'      # next job tries again
Stop-AstroStage -Rejected 'the provider refused: name taken'   # stage fails, run stops
```

Only use `-NotStarted` when you are sure.

### `New-AstroRunbook` and `Invoke-AstroRunbook`

`New-AstroRunbook` takes `-Name`, `-Stages`, and optionally `-Version` (your
label), `-Path` (the runbook file; defaults to the calling script) and
`-Sources` (extra files or folders to pin). Don't rename a runbook that has runs
in flight: the name is part of every storage key.

`Invoke-AstroRunbook` takes:

| Parameter | Meaning | Default |
| --- | --- | --- |
| `-Runbook` | From `New-AstroRunbook` | required |
| `-RunId` | Names this piece of work. Pass the same value to every job of the run | required |
| `-ResourceId` | What the run acts on; one lease per resource | required |
| `-Parameters` | Run parameters, fixed for the life of the run id | `@{}` |
| `-StartedBy` | Who asked for the run | `automation` |
| `-Context` | From `New-AstroContext` | built from `ASTROMECH_STORAGE_ACCOUNT` |
| `-TimeBudgetMinutes` | When to stop cleanly between stages | 165 |
| `-LeaseMinutes` | Lease length between renewals | 5 |
| `-NoHeartbeat` | Don't renew the lease in the background | off |
| `-AllowSelfApproval` | Run even if this identity can write approvals (trials only). Without it, a run whose identity can write to the approvals table refuses to start | off |
| `-PassThru` | Return the summary as an object: no output lines, no error | off |

Each Automation job has a new job id, so the run id must be one you choose (a
change number, the pipeline run id).

### Version pin

As in the CLI, a run is pinned to a fingerprint. It covers the stage
declaration (ids, reversibility, gates and the text of each script block), the
runbook file when readable, `-Sources`, the module version and the `-Version`
label. A job that finds different code ends `runbook-changed` and does nothing.
An approver accepts the change for one run with `Approve-AstroRepin`.

## 4. Commands

| Command | Who | What it does |
| --- | --- | --- |
| `New-AstroContext` | everyone | Says where the state lives and how to sign in |
| `Initialize-AstroStorage` | setup | Creates the tables and the audit container (not the retention policy). `-ApprovalsOnly` for the approver |
| `New-AstroStage`, `New-AstroRunbook` | author | Declare stages and bundle them |
| `New-AstroRunbookStage` | author | Declares a stage that runs another runbook, of any type, as its own job |
| `New-AstroScriptStage` | author | Declares a stage that runs a Python, PowerShell, Bash or C# script |
| `Invoke-AstroRunbook` | author | Runs or resumes a run |
| `Stop-AstroStage` | author | Inside `-Act`: "nothing started" or "definitely refused" |
| `Save-AstroOperation` | author | Inside `-Act`: saves the URL of a request Azure accepted, so a later job can ask how it went |
| `Approve-AstroStage` | approver | Records an approval for a gated stage |
| `Approve-AstroRepin` | approver | Accepts changed runbook code for one run |
| `Reset-AstroStage` | operator | Reopens a failed or stuck stage (`-ConfirmIrreversible` for an irreversible one) |
| `Get-AstroRunStatus` | operator | Shows a run across all its jobs, including whether a job holds the lease |
| `Get-AstroAudit`, `Test-AstroAudit` | operator | Reads the audit trail; checks its hash chain |

Each has full help: `Get-Help Invoke-AstroRunbook -Full`.

**`New-AstroContext`** has four forms:

```powershell
New-AstroContext -StorageAccount mystorageacct                 # Azure: managed identity
New-AstroContext -StorageAccount mystorageacct -ClientId <id>  # user-assigned identity
New-AstroContext -UseDevelopmentStorage -AllowMutableAudit     # Azurite on this machine
New-AstroContext -InMemory                                     # tests
```

`-ConnectionString` is also accepted, for local addresses only, so it can never
point at a real storage account. Other options: `-StateTable`, `-ApprovalsTable`,
`-AuditStore Blob|Table` (default `Blob`), `-AuditContainer`, `-AuditTable`,
`-WorkloadIdentity` (the name recorded in the audit trail) and `-PollSeconds`
(how often to ask Azure about a slow change, default 30).

## 5. Gates, and who supplies the approver

Whatever starts the Automation job supplies the approver: an Azure DevOps or
GitHub Actions pipeline, Jenkins, a webhook or a person in the portal. With a
pipeline, for example:

1. The pipeline starts the Automation job with a run id.
2. The job runs every stage it can, then stops at the gate. Its last output line
   is `ASTROMECH_SUMMARY {...}` with `"outcome":"waiting-for-approval"`.
3. The pipeline waits for a person to approve (in Azure DevOps, an environment
   approval).
4. The pipeline starts the **approver runbook**, which calls
   `Approve-AstroStage` under a **separate approver identity**, with the
   approver's name (`-By`) and a link to the approval (`-Evidence`).
5. The pipeline starts a new job with the **same run id**. Finished stages are
   skipped and the gated stage runs.

Why a separate identity: the runbook's identity can only read the approvals
table, so a run can never approve its own gate. `Invoke-AstroRunbook` checks
this before every run and refuses if its identity can write approvals
(`-AllowSelfApproval` overrides it for a trial). Approvals are insert-only; the
first for a stage stands. Astromech doesn't decide who may approve. The caller
says who did and points at its evidence. For four eyes, pass
`-RequireDistinctApprover` to `Approve-AstroStage` (or `Approve-Stage.ps1`): it
refuses an approval whose only approver started the run.

`Approve-AstroStage` signs in with a managed identity, so it runs as a
runbook too: [Approve-Stage.ps1](../samples/automation/approve-stage/Approve-Stage.ps1),
in a second Automation account whose managed identity is the only one that
can write approvals. The pipeline's own identity only needs the right to start
jobs in that account, and only after a person approves.
[astromech-automation.yml](../samples/github-actions/astromech-automation.yml)
runs this whole flow from GitHub Actions, and
[Calling Astromech from any tool](calling-astromech.md) gives the contract for
any other caller.

## 6. The 3-hour limit and the `paused` outcome

Azure Automation stops a cloud job after three hours, with no warning assumed.
So the module keeps a **time budget** (`-TimeBudgetMinutes`, default 165, which
is 2h45m).

Before each stage, it checks: time used so far plus the stage's `-MaxMinutes`.
If that would pass the budget, the job stops cleanly **before** the stage with
outcome `paused` (code 6). The job ends Completed, nothing is half-done, and the
message says how much time was used.

**To continue, start a new job with the same run id.** Finished stages are
skipped. Whatever started the first job starts the next: the pipeline, a
schedule, a webhook or a person in the portal.

A job also ends `paused` **during** a stage when Azure is still working on a
slow change the stage started and the stage's `-MaxMinutes` are used up. The
operation URL is saved, so the next job carries on waiting (see
[slow Azure changes](#slow-azure-changes-in-automation)).

Keep each stage well inside the limit. `-MaxMinutes` can be at most 170, and a
stage whose `-MaxMinutes` is larger than the budget is refused up front, because
it could never start. For a long wait, save the operation URL and let Astromech
wait, as above.

## 7. Outcomes

`Invoke-AstroRunbook` ends every job with an `ASTROMECH_SUMMARY` line. Read
`outcome` from it:

| Outcome | Code | Meaning | Job ends |
| --- | --- | --- | --- |
| `succeeded` | 0 | All stages done | Completed |
| `failed` | 1 | A stage failed | Failed |
| `waiting-for-approval` | 2 | Stopped at a gate | Completed |
| `indeterminate` | 3 | A person must look before anything more runs | Failed |
| `lease-lost` | 3 | This job lost the lease and stopped | Failed |
| `busy` | 4 | Another job holds the lease; nothing was done | Completed |
| `runbook-changed` | 5 | The code is not what the run began with | Failed |
| `paused` | 6 | Time budget nearly spent, Azure is still working on a step, or the lease could not be stretched to cover the next stage; start a new job | Completed |

The codes match the CLI. The summary also holds `stage`, `message`, each
stage's state, and `audit_head`, the hash of the last audit record. Keep it (the
job log does) and compare it later with `Test-AstroAudit`'s `.HeadHash`.

## 8. Storage shared with the CLI

The layout is the same as the CLI's (same table names, keys, columns, audit JSON
and hash), so each tool can read the other's runs. Tests on Azurite check both
directions.

| Where | Holds | Runbook identity | Approver identity |
| --- | --- | --- | --- |
| Table `astromech` | Lease, ledger and run records | read and write | read (optional) |
| Table `astromechapprovals` | Approvals and repins | **read only** | write |
| Container `astromech-audit` | One append blob per run | write | write (optional) |

Set a time-based retention policy with protected append writes on the audit
container (see
[Write-once audit container](core-spine-components.md#write-once-audit-container)).
The module refuses to write the blob audit to a container without one, unless
you pass `-AllowMutableAudit` (emulator or trial only). `-AuditStore Table`
uses a table `astromechaudit` instead.

## 9. Troubleshooting

| You see | What to do |
| --- | --- |
| `no managed identity here (IDENTITY_ENDPOINT is not set)` | You're outside Azure. Use `New-AstroContext -UseDevelopmentStorage` locally |
| `a connection string is for a local emulator only` | Use `-StorageAccount` in Azure |
| `say where the state lives` | Pass `-Context`, or set `ASTROMECH_STORAGE_ACCOUNT` |
| `stage '...' may take N minutes, more than the job's budget` | Lower that stage's `-MaxMinutes` or raise `-TimeBudgetMinutes` |
| Outcome `paused` | Start a new job with the same run id |
| Outcome `busy` | Another job holds the lease. `Get-AstroRunStatus` shows it |
| Outcome `indeterminate` | Check the resource. If the step didn't happen, `Reset-AstroStage ... -Reason "..."` (with `-ConfirmIrreversible` if needed), then a new job |
| `indeterminate`, "Azure is not working on it now, and the change is not there" | A stage was started, and the resource is idle and unchanged: the request was refused or never arrived. Check, then `Reset-AstroStage ... -ConfirmIrreversible` to send it again |
| Outcome `runbook-changed` | Put the old code back, or have the approver run `Approve-AstroRepin` |
| Blob audit refuses the container | Set the retention policy, or `-AllowMutableAudit` on an emulator |

---

# Samples

Samples are in [samples](../samples/README.md): `samples/cli` for the CLI and
`samples/automation` for Astromech.Automation, with one folder per sample.
Start with `hello`, then pick the sample in your language. The
[CLI samples guide](../samples/cli/README.md) and the
[Automation samples guide](../samples/automation/README.md) give each one's
parameters, stages and exact commands. Run the CLI samples from the repo root.

| Sample | What it does | Written in | Needs |
| --- | --- | --- | --- |
| [hello](../samples/cli/hello/runbook.py) | Sets a value in a local JSON file | Python classes | nothing extra |
| [script_python](../samples/cli/script_python/runbook.py) | Same, as scripts | Python scripts | nothing extra |
| [script_pwsh](../samples/cli/script_pwsh/runbook.py) | Same, as scripts | PowerShell 7 | `pwsh` |
| [script_csharp](../samples/cli/script_csharp/runbook.py) | Same, as scripts | single-file C# | .NET 10 SDK |
| [script_bash_az](../samples/cli/script_bash_az/runbook.py) | Tags an Azure resource group | Bash + Azure CLI | `bash`, `az` on a personal account |
| [child_runbook](../samples/cli/child_runbook/runbook.py) | Runs a Python 3 and a PowerShell 5.1 runbook, each as its own Automation job | Automation runbooks | an Automation account with the two children published |
| [cosmos_failover_python](../samples/cli/cosmos_failover_python/runbook.py), [_pwsh](../samples/cli/cosmos_failover_pwsh/runbook.py), [_bash_az](../samples/cli/cosmos_failover_bash_az/runbook.py) | Planned failover of a Cosmos DB account's write region | Python, PowerShell or Bash, with the Azure CLI | `az` on a personal account |
| [Hello.ps1](../samples/automation/hello/Hello.ps1) | Sets a value in a local JSON file | Astromech.Automation | nothing extra; runs on Azurite too |
| [Script-Stages.ps1](../samples/automation/script-stages/Script-Stages.ps1) | Same, with each stage a script file | Astromech.Automation | a Hybrid Worker or your own machine |
| [Script-Languages.ps1](../samples/automation/script-languages/Script-Languages.ps1) | Same, running the CLI samples' Python, PowerShell or C# scripts | Astromech.Automation | a Hybrid Worker or your own machine, with the interpreter |
| [Child-Runbook.ps1](../samples/automation/child-runbook/Child-Runbook.ps1) | Runs a Python 3 and a PowerShell 5.1 runbook, each as its own job | Astromech.Automation | the two children published in the Automation account |
| [Tag-ResourceGroup.ps1](../samples/automation/tag-resource-group/Tag-ResourceGroup.ps1) | Sets the `env` tag on a resource group, behind a gate | Astromech.Automation | Azure Automation, Az.Resources |
| [Cosmos-Failover.ps1](../samples/automation/cosmos-failover/Cosmos-Failover.ps1) | Planned failover of a Cosmos DB account's write region. Saves Azure's operation URL so a later job can keep waiting | Astromech.Automation | Azure Automation, Az.Accounts |
| [Bicep](../samples/bicep/README.md), [ARM JSON](../samples/arm/README.md), [Terraform](../samples/terraform/README.md) ([guide](../samples/deployment-script/README.md)) | The Bash Cosmos failover, run in an Azure deploymentScript. Bicep, ARM JSON and Terraform versions, with a pipeline that shows the log live | Bicep, ARM JSON or Terraform, plus Bash | an Azure subscription and a user-assigned managed identity |
| [Sample pipelines](../samples/pipelines/README.md) | Run to the gate, wait on an ADO approval, approve, run again | Azure DevOps YAML | see [section 7](#7-call-it-from-a-pipeline-or-any-other-tool) |

The CLI samples that call `az` (`script_bash_az` and the Cosmos failovers) act
on real Azure, so they turn on the [az guard](#5-use-the-azure-cli-safely-the-az-guard).

---

# Words used in this guide

| Word | Meaning |
| --- | --- |
| **Runbook** | An ordered list of stages, with an id |
| **Stage** | One step, with its own gate and reversibility |
| **Run** | One piece of work through a runbook, named by a run id you choose. Re-running the same id resumes it |
| **Job** | (Automation) One execution. A run can span several jobs |
| **Resource** | What a run acts on. Only one worker holds its lease at a time |
| **Lease** | A time-limited claim on a resource, renewed by a heartbeat |
| **Fencing token** | A number that rises with each new lease, so a stale worker's writes are refused |
| **Ledger** | The record of each stage's state, so a resume skips finished work |
| **Gate** | A stage that needs a recorded approval first |
| **Pin** | The fingerprint of the runbook's code a run began with |
| **Repin** | An approver accepting one code change for one run |
| **Audit trail** | Hash-chained records of everything a run did |
