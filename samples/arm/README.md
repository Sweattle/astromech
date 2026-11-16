# ARM JSON samples

| Sample | What it does |
| --- | --- |
| [cosmos-failover/azuredeploy.json](cosmos-failover/azuredeploy.json) | Fails over a Cosmos DB account's write region with the Astromech CLI, run in an Azure deploymentScript as a user-assigned managed identity. A new `forceUpdateTag` reruns it, and the run carries on from where it stopped |

The same deployment also comes as [Bicep](../bicep/README.md) and
[Terraform](../terraform/README.md). Each version is written by hand and
stands alone.

The template has `//` comments, which ARM accepts when you deploy with `az` or
Azure PowerShell. The portal's template editor may not, so deploy it from the
command line.

**To use it:** follow the [deploymentScript guide](../deployment-script/README.md).
It covers the one-time setup (storage, tables, identity roles, publishing the
bundle), the parameters, and how to deploy by hand or from the
[sample pipeline](../pipelines/cosmos-failover-deployment-script.yml) with a
live log.

Quick deploy, once the setup is done:

```bash
az deployment group create -g <group> \
  --template-file samples/arm/cosmos-failover/azuredeploy.json \
  --parameters @my.parameters.json
```
