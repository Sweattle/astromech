# Bicep samples

| Sample | What it does |
| --- | --- |
| [cosmos-failover/main.bicep](cosmos-failover/main.bicep) | Fails over a Cosmos DB account's write region with the Astromech CLI, run in an Azure deploymentScript as a user-assigned managed identity. A new `forceUpdateTag` reruns it, and the run carries on from where it stopped |

The same deployment also comes as [ARM JSON](../arm/README.md) and
[Terraform](../terraform/README.md). Each version is written by hand and
stands alone.

**To use it:** follow the [deploymentScript guide](../deployment-script/README.md).
It covers the one-time setup (storage, tables, identity roles, publishing the
bundle), the parameters, and how to deploy by hand or from the
[sample pipeline](../pipelines/cosmos-failover-deployment-script.yml) with a
live log.

Quick deploy, once the setup is done:

```bash
az deployment group create -g <group> \
  --template-file samples/bicep/cosmos-failover/main.bicep \
  --parameters @my.parameters.json
```
