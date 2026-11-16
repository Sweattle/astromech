# Terraform samples

| Sample | What it does |
| --- | --- |
| [cosmos-failover](cosmos-failover) | Fails over a Cosmos DB account's write region with the Astromech CLI, run in an Azure deploymentScript as a user-assigned managed identity. It is declared with the azapi provider's `azapi_resource`. A new `force_update_tag` reruns it, and the run carries on from where it stopped |

The same deployment also comes as [Bicep](../bicep/README.md) and
[ARM JSON](../arm/README.md). Each version is written by hand and stands
alone. The variables match the template parameters, in snake_case.

| File | What it is |
| --- | --- |
| [versions.tf](cosmos-failover/versions.tf) | Terraform and provider versions, and the state backend (a blob in your storage account) |
| [variables.tf](cosmos-failover/variables.tf) | Every value the sample needs; nothing is hardcoded |
| [main.tf](cosmos-failover/main.tf) | The deploymentScript |
| [outputs.tf](cosmos-failover/outputs.tf) | The run's outcome, for the pipeline |

**To use it:** follow the [deploymentScript guide](../deployment-script/README.md).
It covers the one-time setup (storage, tables, identity roles, publishing the
bundle), and how to deploy by hand or from the
[sample pipeline](../pipelines/cosmos-failover-deployment-script.yml) with a
live log. Terraform also needs a blob container for its state.

Quick deploy, once the setup is done:

```bash
terraform -chdir=samples/terraform/cosmos-failover init \
  -backend-config="tenant_id=<tenant>" -backend-config="subscription_id=<subscription>" \
  -backend-config="resource_group_name=<storage group>" -backend-config="storage_account_name=<account>" \
  -backend-config="container_name=<state container>" -backend-config="key=astromech-cf-<run id>.tfstate"
terraform -chdir=samples/terraform/cosmos-failover apply -var-file=my.tfvars
```
