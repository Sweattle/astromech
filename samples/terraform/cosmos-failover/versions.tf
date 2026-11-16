# versions.tf: the Terraform and provider versions, and where the state lives.
#
# The Terraform version of the sample. samples/bicep/cosmos-failover/main.bicep
# and samples/arm/cosmos-failover/azuredeploy.json do the same job; all three are written by hand and stand alone.

terraform {
  # 1.5 or later, for plantimestamp() (see force_update_tag in main.tf).
  required_version = ">= 1.5"

  required_providers {
    # azapi speaks to Azure Resource Manager directly, with the same resource
    # types and API versions as an ARM template. The deploymentScript is
    # declared with it, as Microsoft.Resources/deploymentScripts@2023-08-01.
    azapi = {
      source  = "Azure/azapi"
      version = "~> 2.0"
    }
  }

  # Terraform keeps its state in a blob in your storage account. The backend
  # can't read variables, so the account, container and key are given at
  # `terraform init` time, for example:
  #
  #   terraform init \
  #     -backend-config="tenant_id=<tenant id>" \
  #     -backend-config="subscription_id=<subscription of the storage account>" \
  #     -backend-config="resource_group_name=<its resource group>" \
  #     -backend-config="storage_account_name=<storage account>" \
  #     -backend-config="container_name=<state container>" \
  #     -backend-config="key=astromech-cf-<run id>.tfstate"
  #
  # One state file per run id, so each failover run has its own.
  backend "azurerm" {
    # Sign in to storage with Azure AD (no account key).
    use_azuread_auth = true
  }
}

# The provider signs in through the Azure CLI: `az login` on your own machine,
# or the AzureCLI@2 task's sign-in in the pipeline. The tenant and
# subscription are pinned here, so it can never land anywhere else.
provider "azapi" {
  tenant_id       = var.tenant_id
  subscription_id = var.subscription_id
}
