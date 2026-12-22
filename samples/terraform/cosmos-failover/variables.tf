# variables.tf: every value the sample needs. Nothing about a tenant,
# subscription or account is written into the code. These match the
# parameters of main.bicep and azuredeploy.json, in snake_case.

# --- Where things are ---------------------------------------------------------

variable "tenant_id" {
  description = "Tenant (directory) id to work in. The script refuses to run if az is signed in anywhere else, and the az guard only allows this tenant."
  type        = string
}

variable "subscription_id" {
  description = "Subscription id of the Cosmos DB account and of the resource group that holds the deploymentScript. The managed identity is looked up here too, unless identity_subscription_id says otherwise."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group to put the deploymentScript in. (An ARM deployment gets this from `-g`; Terraform needs it spelled out.)"
  type        = string
}

variable "location" {
  description = "Azure region for the deploymentScript and its container. Leave null to use the resource group's region."
  type        = string
  default     = null
}

# --- Storage: the bundle, the logs, and Astromech's tables -------------------

variable "storage_account_name" {
  description = "Storage account holding the bundle, the uploaded logs, and the Astromech tables (state, approvals) and write-once audit container."
  type        = string
}

variable "storage_container_name" {
  description = "Blob container holding the bundle and the logs."
  type        = string
}

variable "bundle_blob_name" {
  description = "Name of the bundle blob in the container (what publish.sh uploaded)."
  type        = string
  default     = "astromech/bundle.tar.gz"
}

# --- The Cosmos DB account to fail over --------------------------------------

variable "cosmos_resource_group" {
  description = "Resource group of the Cosmos DB account."
  type        = string
}

variable "cosmos_account_name" {
  description = "Name of the Cosmos DB account."
  type        = string
}

variable "target_region" {
  description = "Region to write in after the failover. It must already hold a copy of the data. \"West US\" and \"westus\" both work."
  type        = string
}

# --- The identity the script runs as ------------------------------------------

variable "identity_name" {
  description = "Name of the user-assigned managed identity the script runs as."
  type        = string
}

variable "identity_resource_group" {
  description = "Resource group of the user-assigned managed identity."
  type        = string
}

variable "identity_subscription_id" {
  description = "Subscription of the user-assigned managed identity. Leave null to use subscription_id."
  type        = string
  default     = null
}

# --- The run --------------------------------------------------------------------

variable "run_id" {
  description = "Astromech run id. Keep it the same for every rerun of one failover; use a new one for a new failover (a fail-back, say)."
  type        = string

  validation {
    condition     = length(var.run_id) >= 1 && length(var.run_id) <= 40
    error_message = "run_id must be 1 to 40 characters."
  }
}

variable "script_name" {
  description = "Name of the deploymentScript resource. Leave null for astromech-cf-<run id>: one per run id, so reruns update the same resource."
  type        = string
  default     = null
}

variable "approver" {
  description = "Who approved the failover in the Azure DevOps environment check. Empty on the first apply, which stops at the approval gate."
  type        = string
  default     = ""
}

variable "approval_evidence" {
  description = "Link to the approval record (the pipeline passes the build URL). Optional."
  type        = string
  default     = ""
}

variable "force_update_tag" {
  description = "Change this to make Azure run the script again. Leave null to use the time of the plan, which is new on every apply."
  type        = string
  default     = null
}

variable "az_cli_version" {
  description = "Azure CLI version of the script container image."
  type        = string
  default     = "2.63.0"
}
