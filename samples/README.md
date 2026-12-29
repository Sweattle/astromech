# Samples

Every sample here is commented step by step. Pick what you want to
do, and the table points you to the folder that does it.

## What do you want to do?

| I want to | Go to |
| --- | --- |
| Try Astromech on my own machine, with no cloud account | [cli/hello](cli/hello/runbook.py) |
| See a longer runbook on the panel, with a pretend region failover | [cli/region_failover](cli/region_failover/runbook.py) |
| Write stages as scripts in Python, PowerShell or C# | [cli/script_python](cli/script_python/runbook.py), [cli/script_pwsh](cli/script_pwsh/runbook.py), [cli/script_csharp](cli/script_csharp/runbook.py) |
| Change Azure with the Azure CLI, behind an approval gate | [cli/script_bash_az](cli/script_bash_az/runbook.py) (tags a resource group) |
| Fail over a Cosmos DB account's write region | [cli/cosmos_failover_python](cli/cosmos_failover_python/runbook.py), [cli/cosmos_failover_pwsh](cli/cosmos_failover_pwsh/runbook.py), [cli/cosmos_failover_bash_az](cli/cosmos_failover_bash_az/runbook.py) |
| Run a runbook from Azure DevOps, with a person approving the gate | [pipelines](pipelines/README.md) |
| Run a runbook from GitHub Actions, CLI or Automation, with a person approving the gate | [github-actions](github-actions/README.md) |
| Call Astromech from Jenkins, GitLab or any other tool | [Calling Astromech from any tool](../docs/calling-astromech.md) |
| Run runbooks inside Azure Automation, in PowerShell 7 | [automation](automation/README.md) |
| Deploy the Cosmos failover with **Bicep** | [bicep/cosmos-failover](bicep/README.md) |
| Deploy the Cosmos failover with an **ARM JSON** template | [arm/cosmos-failover](arm/README.md) |
| Deploy the Cosmos failover with **Terraform** | [terraform/cosmos-failover](terraform/README.md) |

## The folders

| Folder | What's in it | Guide |
| --- | --- | --- |
| [cli](cli) | Runbooks for the **Astromech CLI** (Python): the `astromech` command, run on your own machine or any CI agent | [CLI samples guide](cli/README.md) |
| [automation](automation) | Runbooks for **Astromech.Automation** (PowerShell 7), which run inside Azure Automation | [Automation samples guide](automation/README.md) |
| [bicep](bicep) | Bicep templates | [Bicep samples](bicep/README.md) |
| [arm](arm) | ARM JSON templates | [ARM samples](arm/README.md) |
| [terraform](terraform) | Terraform configurations (azapi provider) | [Terraform samples](terraform/README.md) |
| [deployment-script](deployment-script) | What the Bicep, ARM and Terraform samples share: the script that runs in Azure, and the scripts that upload and deploy it | [deploymentScript guide](deployment-script/README.md) |
| [pipelines](pipelines) | Azure DevOps pipelines | [Pipeline samples](pipelines/README.md) |
| [github-actions](github-actions) | GitHub Actions workflows, for the CLI and for Automation | [GitHub Actions samples](github-actions/README.md) |

The Bicep, ARM and Terraform samples are three versions of the same thing. Each
one runs the [cli/cosmos_failover_bash_az](cli/cosmos_failover_bash_az/runbook.py)
runbook in an Azure deploymentScript. Each is written by hand and stands on its
own, so use whichever tool you already use.

## The same runbooks, in the CLI and in Automation

| What it does | CLI sample | Automation sample |
| --- | --- | --- |
| Sets a value in a local JSON file | [cli/hello](cli/hello) | [automation/hello](automation/hello) |
| The same, with each stage a script file | [cli/script_python](cli/script_python), [cli/script_pwsh](cli/script_pwsh), [cli/script_csharp](cli/script_csharp) | [automation/script-stages](automation/script-stages) |
| Tags an Azure resource group | [cli/script_bash_az](cli/script_bash_az) | [automation/tag-resource-group](automation/tag-resource-group) |
| Planned failover of a Cosmos DB account's write region | [cli/cosmos_failover_python](cli/cosmos_failover_python), [cli/cosmos_failover_pwsh](cli/cosmos_failover_pwsh), [cli/cosmos_failover_bash_az](cli/cosmos_failover_bash_az) | [automation/cosmos-failover](automation/cosmos-failover) |

The CLI has one sample per language. Azure Automation runs PowerShell, so each
group has one Automation sample. The
[Automation guide](automation/README.md#what-is-different-from-the-cli-samples)
says what else differs, and why.
