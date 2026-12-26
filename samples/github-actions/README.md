# GitHub Actions samples

Both workflows stop at Astromech's approval gate, wait for a person on a
GitHub environment with required reviewers, and then carry on. A run that
ends paused (exit 6) is run again with the same run id.

| Workflow | What it does | Copy with it |
| --- | --- | --- |
| [astromech-cli.yml](astromech-cli.yml) | Runs any **Astromech CLI** runbook on the GitHub runner, signed in by OIDC with `--credential github-actions` | [scripts/astromech-run.sh](scripts/astromech-run.sh) |
| [astromech-automation.yml](astromech-automation.yml) | Starts an **Astromech.Automation** runbook job in Azure Automation, and records the approval through the [approver runbook](../automation/approve-stage/Approve-Stage.ps1) | [scripts/Start-AstroJob.ps1](scripts/Start-AstroJob.ps1) |

To use one, copy the workflow to `.github/workflows/` and its script to
`.github/scripts/`. Each workflow's top comment lists what to set up first.

## How the approver gets in

Astromech records whoever the caller names as the approver, so the gate is
only as strong as the caller's control over who can record an approval. In
both workflows:

1. The approve job targets the `astromech-approvals` environment. Its
   required reviewers make the job wait for a person.
2. The identity that can record approvals has **one** federated credential,
   for the subject `repo:<owner>/<repo>:environment:astromech-approvals`.
   GitHub issues that subject only to a job in that environment, which runs
   only after a reviewer approves. Editing the YAML can't get around it.
3. The job reads the reviewer's login from GitHub's approvals API for this
   run and passes it as the approver, with the run's URL as evidence. If it
   finds no reviewer, it fails instead of recording a guess.

Turn on **Prevent self-review** on the environment, so the person who started
the run can't approve it.

## No secrets

Every sign-in is workload identity federation: GitHub's OIDC token is traded
for an Azure token. The repository holds only client ids and names, as
variables. There is no client secret or certificate to store or rotate.

The contract these workflows follow (parameters, run id, approver, exit codes,
logs) is the same for any caller. [Calling Astromech from any
tool](../../docs/calling-astromech.md) describes it.
