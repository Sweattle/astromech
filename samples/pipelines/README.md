# Azure DevOps pipeline samples

Both pipelines stop at Astromech's approval gate, wait for a person on an Azure
DevOps environment **Approvals** check, and then carry on. Neither has run in
a real Azure DevOps organization yet.

| Pipeline | What it does | Guide |
| --- | --- | --- |
| [azure-pipelines.yml](azure-pipelines.yml) | Runs any CLI runbook on the pipeline agent. It uses two identities, so the runner can't approve its own gate | [User guide, "Run it from Azure DevOps"](../../docs/user-guide.md#7-run-it-from-azure-devops) |
| [cosmos-failover-deployment-script.yml](cosmos-failover-deployment-script.yml) | Runs the Cosmos DB failover in an Azure deploymentScript. You choose the Bicep, ARM JSON or Terraform version. It shows the script's log live and passes the approver into the template | [deploymentScript guide](../deployment-script/README.md) |

To use one, make a new pipeline in Azure DevOps and point it at the file. Each
file's top comment lists what to set up first.
