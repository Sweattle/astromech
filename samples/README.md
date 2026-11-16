# Samples

Astromech is two products, and each has its own folder of samples. Every
sample lives in a folder of its own, with any scripts it runs beside it.

| Folder | For | Guide |
| --- | --- | --- |
| [cli](cli) | The **Astromech CLI** (Python). Runbooks you run with the `astromech` command, from a pipeline or your own machine | [CLI samples guide](cli/README.md) |
| [automation](automation) | **Astromech.Automation** (PowerShell 7). Runbooks that run inside Azure Automation | [Automation samples guide](automation/README.md) |

## The same runbooks, in both

| What it does | CLI sample | Automation sample |
| --- | --- | --- |
| Sets a value in a local JSON file | [cli/hello](cli/hello) | [automation/hello](automation/hello) |
| The same, with each stage a script file | [cli/script_python](cli/script_python), [cli/script_pwsh](cli/script_pwsh), [cli/script_csharp](cli/script_csharp) | [automation/script-stages](automation/script-stages) |
| Tags an Azure resource group | [cli/script_bash_az](cli/script_bash_az) | [automation/tag-resource-group](automation/tag-resource-group) |
| Planned failover of a Cosmos DB account's write region | [cli/cosmos_failover_python](cli/cosmos_failover_python), [cli/cosmos_failover_pwsh](cli/cosmos_failover_pwsh), [cli/cosmos_failover_bash_az](cli/cosmos_failover_bash_az) | [automation/cosmos-failover](automation/cosmos-failover) |
| The same failover, run in an Azure deploymentScript (Bicep, ARM JSON or Terraform) | [cli/cosmos_failover_deployment_script](cli/cosmos_failover_deployment_script) | |

The CLI has one sample per language. Azure Automation runs PowerShell, so
each group has one Automation sample. The
[Automation guide](automation/README.md#what-is-different-from-the-cli-samples)
says what else differs, and why.
