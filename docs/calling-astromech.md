# Calling Astromech from any tool

Astromech doesn't run inside your CI. It runs as the `astromech` command
(the CLI) or as a runbook job in Azure Automation (Astromech.Automation), and
any tool that can run a command or start a job can drive it: Azure DevOps,
GitHub Actions, Jenkins, GitLab, a scheduler, or a person at a terminal.

This page is the whole contract a caller needs. The
[Azure DevOps](../samples/pipelines/README.md) and
[GitHub Actions](../samples/github-actions/README.md) samples follow it step
by step.

## The loop

Every caller does the same four things:

1. **Run** with a run id. Astromech does every stage it can.
2. **Read the exit code** (CLI) or the `outcome` in the summary line
   (Automation).
3. If it is **2, waiting for approval**: get a person's approval in your own
   tool, record it with the approver identity, and run again.
4. If it is **6, paused**: run again. Nothing is wrong.

Running again always means **the same run id and the same parameters**. Finished
stages are skipped, and nothing irreversible is done twice.

## Parameters

| What | CLI | Automation runbook |
| --- | --- | --- |
| Run id | `--run-id` or `ASTROMECH_RUN_ID` | `-RunId` |
| What the run acts on (one run at a time per resource) | `--resource` or `ASTROMECH_RESOURCE` | `-ResourceId` (most samples set it from their own parameters) |
| The runbook's own parameters | `--parameter key=value`, repeated, or `--parameters-file` | The runbook's parameters |
| Who asked for the run | `--started-by` | `-StartedBy` |
| Where state lives | `--table-endpoint` or `ASTROMECH_TABLE_ENDPOINT` | `-StorageAccount` |
| How to sign in | `--credential managed-identity`, `azure-pipelines` or `github-actions` | The Automation account's managed identity |

Every CLI option is also an environment variable, so a caller can set them
once. The [user guide](user-guide.md#settings) lists them all.

**The run id.** It names one piece of work, from the first try to the last.
Use your tool's id for one run of the pipeline, so a rerun of the same
pipeline run resumes it: `$(Build.BuildId)` in Azure DevOps, `github.run_id`
in GitHub Actions, `$CI_PIPELINE_ID` in GitLab. Where a rerun gets a new id
(a Jenkins rebuild gets a new build number), take the run id as a pipeline
parameter and pass the same value again. A new run id starts a new run.

**Signing in.** Astromech takes no secrets. On an Azure VM or agent it uses
the managed identity. In Azure DevOps and GitHub Actions it uses the
pipeline's own identity by workload identity federation. Anywhere else, run
it on a machine with a managed identity (a self-hosted agent in Azure), or
start the Automation runbook, which signs in as the Automation account.

## How the approver gets passed in

Astromech doesn't decide who may approve. Your tool does that, and tells
Astromech who did. Astromech records it once, never changes it, and audits
it.

| | CLI | Automation |
| --- | --- | --- |
| Record an approval | `astromech approve --run-id <id> --stage <stage> --by <who> --evidence <url>` | Start the [approver runbook](../samples/automation/approve-stage/Approve-Stage.ps1) with `-RunbookId`, `-RunId`, `-StageId`, `-By`, `-Evidence` |
| Which stage | `stage` in the run's result | `stage` in the summary line |
| Runs as | The **approver** identity | The **approver** Automation account's managed identity |

Three rules make the gate hold:

- **Two identities.** The one that runs runbooks can read approvals but not
  write them. Only the approver identity can write them. So a run can never
  approve its own gate. Every run checks this before it starts, and refuses
  (exit 64) if its identity can write approvals.
- **The approver identity is locked behind your tool's approval.** In Azure
  DevOps, put an Approvals check on its service connection. In GitHub, give
  it only a federated credential for the protected environment. Elsewhere,
  keep it out of the runner's reach, for example in a separate job that only
  approvers can start. However you do it, no job should be able to use it
  before a person approves.
- **Look the approver up; don't take it from a parameter.** Read the name
  from your tool's own approval record (the ADO approvals API, GitHub's
  run approvals API, the Jenkins `input` step's `submitter`). If you can't
  find one, fail. Never record a guess.

`--evidence` points at your tool's record of the approval, such as the
pipeline run's URL. Approvals are insert-only. The first one for a stage
stands, and approving again changes nothing.

## Exit codes

The CLI exits with these codes. An Automation job writes the same code as
`exit_code` in its summary line.

| Code | Outcome | What the caller does |
| --- | --- | --- |
| 0 | `succeeded` | Nothing. The run is done |
| 1 | `failed` | Fail the pipeline. A person fixes the cause. If the stage's `state` in the result is `failed`, they reopen it first (`astromech reopen`, `Reset-AstroStage`): until then every new run stops there. Then they run the same run id again |
| 2 | `waiting-for-approval` | Wait for a person's approval in your tool, record it (above), then run again with the same run id |
| 3 | `indeterminate` (or `lease-lost`) | Fail and page a person. The real system must be checked before anything more runs |
| 4 | `busy` | Another run holds this resource. Nothing was done. Try again later |
| 5 | `runbook-changed` | The code changed since the run began. Nothing was done. Put the old code back, or have the approver accept the change (`astromech repin`, `Approve-AstroRepin`) |
| 6 | `paused` | **Run again with the same run id.** Azure is still working on a step, or an Automation job used up its time. Nothing is wrong, and running again just keeps waiting. If the result's `run.state` is `paused`, a person asked for the pause: leave it until they want it to carry on |
| 64 | `bad-request` | Fix the command: an unknown runbook, run or stage, or a missing setting |

Codes 2 and 6 are the two a caller loops on. Every other code ends the
pipeline. If your tool treats any non-zero exit as failure:

- For **2**, pass `--wait-ok` to get 0 instead, and read `outcome` from the
  result file. Or catch the 2 yourself.
- For **6**, run again a few times in the same job, then fail. Your tool's
  "rerun failed jobs" keeps the run id, so the run carries on from there.

A run with more than one gate stops at each one. Repeat the approve step for
each.

## Reading what happened

| | CLI | Automation |
| --- | --- | --- |
| Progress | One line per stage on stdout | One line per stage in the job's Output stream |
| Machine-readable result | `--result-file result.json`, or `--json` to print only the JSON | The last Output line: `ASTROMECH_SUMMARY {json}` |
| Key fields | `outcome`, `exit_code`, `stage`, `run_id`, `message`, `stages` | The same, plus `runbook_id` and `audit_head` |
| Pipeline integration | In Azure DevOps, errors go to the run summary and `outcome`, `exitCode`, `stage`, `runId` become output variables (and `runbook`, `runbookRunId` for a [runbook set](user-guide.md#running-a-set-from-the-command-line)) | Read the summary from the job output (`Get-AzAutomationJobOutputRecord`) |
| Full history of a run | `astromech status` | `Get-AstroRunStatus` |
| Audit trail | `astromech audit` checks the hash chain and prints the head hash | `Test-AstroAudit` |

Keep the result file or the job log with the pipeline run. The audit head
hash in it lets you prove later that nothing was cut off the end of the
audit trail, which lives in a write-once blob in your storage account.

## A caller in a few lines

Any shell-based tool can follow the loop like this:

```bash
# Run until the run is done, waiting at its gate. The run id comes from the
# CI tool, so a rerun of this pipeline run resumes the same Astromech run.
export ASTROMECH_RUN_ID="$CI_RUN_ID"

astromech run --resource my-resource --parameter value=on --result-file result.json
code=$?

if [ "$code" -eq 2 ]; then
  # 1. Wait for a person in your CI tool's own approval step.
  # 2. Read who approved from that tool's record, then, as the approver identity:
  astromech approve --stage "$(jq -r .stage result.json)" --by "$APPROVER" --evidence "$RUN_URL"
  # 3. As the runner identity again, the same run id and parameters:
  astromech run --resource my-resource --parameter value=on --result-file result.json
  code=$?
fi

# 6 means paused: run again with the same run id until it isn't.
while [ "$code" -eq 6 ]; do
  sleep 60
  astromech run --resource my-resource --parameter value=on --result-file result.json
  code=$?
done

exit "$code"
```

Steps 1 and 2 are where tools differ. The samples show them for
[Azure DevOps](../samples/pipelines/azure-pipelines.yml) and
[GitHub Actions](../samples/github-actions/astromech-cli.yml).
