# main.tf: run the Astromech Cosmos DB failover runbook in an Azure
# deploymentScript, with Terraform and the azapi provider.
#
# The same deploymentScript as samples/bicep/cosmos-failover/main.bicep and
# samples/arm/cosmos-failover/azuredeploy.json, written by hand on its own.
# A change to one has to be made to the others as well.
#
# Reruns: Azure runs a deploymentScript again only when one of its properties
# changes. force_update_tag is the property to change. Left null, it is the
# time of the plan, so every `terraform apply` runs the script again. The run
# id stays the same and Astromech keeps its ledger in Azure Table Storage and
# its audit trail in blobs, so a rerun skips finished stages and carries on from where it
# stopped.
#
#   terraform init  -backend-config=...   (see versions.tf)
#   terraform apply -var-file=run.tfvars
#
# `terraform apply` waits until the script ends. The sample pipeline
# (samples/deployment-script/deploy.sh) runs it in the background and prints the script's log while it
# waits.

# --- Values worked out from the variables ---------------------------------------

locals {
  # The defaults that depend on other variables (a variable's default can't).
  identity_subscription_id = coalesce(var.identity_subscription_id, var.subscription_id)
  script_name              = coalesce(var.script_name, "astromech-cf-${var.run_id}")
  # plantimestamp() is the time of this plan: new on every apply, like utcNow()
  # in the templates. It stays the same between plan and apply, so the plan
  # shows exactly what apply will do.
  force_update_tag = coalesce(var.force_update_tag, plantimestamp())

  # The resource group the script goes in, and the identity, as resource ids.
  resource_group_id = "/subscriptions/${var.subscription_id}/resourceGroups/${var.resource_group_name}"
  identity_id       = "/subscriptions/${local.identity_subscription_id}/resourceGroups/${var.identity_resource_group}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/${var.identity_name}"

  # The table endpoint. Public Azure's storage suffix; change it for another
  # cloud (the templates read it from environment().suffixes.storage).
  table_endpoint = "https://${var.storage_account_name}.table.core.windows.net"

  # The bootstrap the container runs. It is short on purpose: download the
  # bundle as the managed identity (--auth-mode login, no keys or SAS), unpack
  # it, and hand over to run.sh, which does the real work and logging. The
  # same text is in main.bicep and azuredeploy.json. In a heredoc, $${...}
  # would be needed for Terraform's own interpolation; plain "$work" is left
  # alone because it isn't followed by a brace.
  bootstrap = <<-EOT
    set -euo pipefail
    work=/tmp/astromech
    mkdir -p "$work"
    echo "downloading $DS_BUNDLE_BLOB from $DS_STORAGE_ACCOUNT/$DS_STORAGE_CONTAINER"
    az storage blob download --auth-mode login --only-show-errors --output none \
      --account-name "$DS_STORAGE_ACCOUNT" --container-name "$DS_STORAGE_CONTAINER" \
      --name "$DS_BUNDLE_BLOB" --file "$work/bundle.tar.gz"
    tar -xzf "$work/bundle.tar.gz" -C "$work"
    exec bash "$work/run.sh"
  EOT
}

# --- Existing things it reads ------------------------------------------------------

# The resource group, read for its region when var.location is null.
data "azapi_resource" "resource_group" {
  type                   = "Microsoft.Resources/resourceGroups@2022-09-01"
  resource_id            = local.resource_group_id
  response_export_values = ["location"]
}

# The managed identity, read for its client id, which Astromech uses to sign
# in to the tables (a container can hold more than one identity).
data "azapi_resource" "identity" {
  type                   = "Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31"
  resource_id            = local.identity_id
  response_export_values = ["properties.clientId"]
}

# --- The deploymentScript -----------------------------------------------------------

resource "azapi_resource" "failover" {
  type      = "Microsoft.Resources/deploymentScripts@2023-08-01"
  name      = local.script_name
  parent_id = local.resource_group_id
  location  = coalesce(var.location, data.azapi_resource.resource_group.output.location)

  # The script runs as this identity: az inside the container is already
  # signed in as it. What it needs is listed in samples/deployment-script/README.md.
  identity {
    type         = "UserAssigned"
    identity_ids = [local.identity_id]
  }

  body = {
    kind = "AzureCLI"
    properties = {
      azCliVersion  = var.az_cli_version
      scriptContent = local.bootstrap
      # A new value makes Azure run the script again (see the top of the file).
      forceUpdateTag = local.force_update_tag
      # The longest the script may run. A failover waits up to an hour, and a
      # rerun after a pause waits again, so a day is plenty.
      timeout = "P1D"
      # Always: delete the container and its storage as soon as the script
      # ends, whatever the result. run.sh uploads the log first, so it survives.
      cleanupPreference = "Always"
      # How long Azure keeps the deploymentScript resource after it ends.
      retentionInterval = "P1D"
      # Settings for the bootstrap and run.sh (DS_*) and for astromech itself
      # (ASTROMECH_*). None is a secret, so all use `value`.
      environmentVariables = [
        # Where to work.
        { name = "DS_TENANT_ID", value = var.tenant_id },
        { name = "DS_SUBSCRIPTION_ID", value = var.subscription_id },
        # Where the bundle is and where the logs go.
        { name = "DS_STORAGE_ACCOUNT", value = var.storage_account_name },
        { name = "DS_STORAGE_CONTAINER", value = var.storage_container_name },
        { name = "DS_BUNDLE_BLOB", value = var.bundle_blob_name },
        # The runbook's inputs.
        { name = "DS_COSMOS_RESOURCE_GROUP", value = var.cosmos_resource_group },
        { name = "DS_COSMOS_ACCOUNT", value = var.cosmos_account_name },
        { name = "DS_TARGET_REGION", value = var.target_region },
        # The approval (empty until the ADO environment check is approved).
        { name = "DS_APPROVER", value = var.approver },
        { name = "DS_APPROVAL_EVIDENCE", value = var.approval_evidence },
        { name = "DS_GATE_STAGE", value = "failover" },
        # Names this rerun's log blob.
        { name = "DS_FORCE_UPDATE_TAG", value = local.force_update_tag },
        # Astromech: which runbook, which run, and what it acts on.
        { name = "ASTROMECH_RUNBOOK", value = "samples.cli.cosmos_failover_bash_az:runbook" },
        { name = "ASTROMECH_RUN_ID", value = var.run_id },
        { name = "ASTROMECH_RESOURCE", value = var.cosmos_account_name },
        # Astromech: state and approvals in Azure Table Storage, so they
        # outlive the script's container and a rerun resumes. The audit trail
        # goes to write-once blobs in the same storage account; the container
        # needs a retention policy (deployment-script/README.md, "Set it up
        # once").
        { name = "ASTROMECH_TABLE_ENDPOINT", value = local.table_endpoint },
        { name = "ASTROMECH_TABLE_NAME", value = "astromech" },
        { name = "ASTROMECH_APPROVALS_TABLE", value = "astromechapprovals" },
        { name = "ASTROMECH_AUDIT_STORE", value = "blob" },
        { name = "ASTROMECH_AUDIT_CONTAINER", value = "astromech-audit" },
        # Astromech: sign in to storage as the managed identity.
        { name = "ASTROMECH_CREDENTIAL", value = "managed-identity" },
        { name = "ASTROMECH_CLIENT_ID", value = data.azapi_resource.identity.output.properties.clientId },
        # Plain progress lines: the pipeline prints this log, and Azure DevOps
        # logging commands in it would act on the pipeline.
        { name = "ASTROMECH_LOG_FORMAT", value = "plain" },
      ]
    }
  }

  # Keep what run.sh wrote to AZ_SCRIPTS_OUTPUT_PATH, for the outputs.
  response_export_values = ["properties.outputs"]

  # Azure fills in some properties itself (status, storage details); without
  # this, azapi's schema check can reject the body for fields it doesn't list.
  schema_validation_enabled = false
}
