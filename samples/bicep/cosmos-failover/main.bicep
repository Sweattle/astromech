// main.bicep: run the Astromech Cosmos DB failover runbook in an Azure
// deploymentScript.
//
// This template, samples/arm/cosmos-failover/azuredeploy.json and
// samples/terraform/cosmos-failover/ are three standalone versions of the same
// thing, each written by hand. Neither is built from the other, so a change to
// one has to be made to the others as well.
//
// What it deploys: one Microsoft.Resources/deploymentScripts resource (AzureCLI
// kind) that runs as a user-assigned managed identity. Its inline bootstrap
// downloads the bundle from your storage account (made by samples/deployment-script/publish.sh) and runs
// the run.sh inside it, which runs the samples.cli.cosmos_failover_bash_az
// runbook with the Astromech CLI.
//
// Reruns: Azure runs a deploymentScript again only when one of its properties
// changes. forceUpdateTag is the property to change: give it a new value (the
// default is the current time) and the script runs again. Because the run id
// stays the same and Astromech keeps its ledger in Azure Table Storage
// and its audit trail in blobs, a rerun skips finished stages and carries on from where it stopped.
//
// Every account value is a parameter. Nothing about a tenant, subscription or
// account is written into the template.
//
// Deploy into the resource group that should hold the deploymentScript:
//   az deployment group create -g <group> --template-file main.bicep --parameters ...
// The sample pipeline (samples/pipelines/cosmos-failover-deployment-script.yml,
// via samples/deployment-script/deploy.sh) does this for you.

// --- Where things are -------------------------------------------------------

@description('Tenant (directory) id to work in. The script refuses to run if az is signed in anywhere else, and the az guard only allows this tenant.')
param tenantId string

@description('Subscription id of the Cosmos DB account. The managed identity is looked up here too, unless identitySubscriptionId says otherwise.')
param subscriptionId string

@description('Azure region for the deploymentScript resource and its container.')
param location string = resourceGroup().location

// --- Storage: the bundle, the logs, and Astromech's tables ------------------

@description('Storage account holding the bundle, the uploaded logs, and the Astromech tables (state, approvals) and write-once audit container.')
param storageAccountName string

@description('Blob container holding the bundle and the logs.')
param storageContainerName string

@description('Name of the bundle blob in the container (what publish.sh uploaded).')
param bundleBlobName string = 'astromech/bundle.tar.gz'

// --- The Cosmos DB account to fail over -------------------------------------

@description('Resource group of the Cosmos DB account.')
param cosmosResourceGroup string

@description('Name of the Cosmos DB account.')
param cosmosAccountName string

@description('Region to write in after the failover. It must already hold a copy of the data. "West US" and "westus" both work.')
param targetRegion string

// --- The identity the script runs as -----------------------------------------

@description('Name of the user-assigned managed identity the script runs as.')
param identityName string

@description('Resource group of the user-assigned managed identity.')
param identityResourceGroup string

@description('Subscription of the user-assigned managed identity. Defaults to subscriptionId.')
param identitySubscriptionId string = subscriptionId

// --- The run -----------------------------------------------------------------

@description('Astromech run id. Keep it the same for every rerun of one failover; use a new one for a new failover (a fail-back, say).')
@minLength(1)
@maxLength(40)
param runId string

@description('Name of the deploymentScript resource. One per run id, so reruns update the same resource.')
param scriptName string = 'astromech-cf-${runId}'

@description('Who approved the failover in the Azure DevOps environment check. Empty on the first deployment, which stops at the approval gate.')
param approver string = ''

@description('Link to the approval record (the pipeline passes the build URL). Optional.')
param approvalEvidence string = ''

@description('Change this to make Azure run the script again. The default, the current time, is new on every deployment.')
param forceUpdateTag string = utcNow()

@description('Azure CLI version of the script container image.')
param azCliVersion string = '2.63.0'

// --- The managed identity ------------------------------------------------------

// `existing`: look the identity up, don't create it. It may live in another
// resource group or subscription, so the scope says where.
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: identityName
  scope: resourceGroup(identitySubscriptionId, identityResourceGroup)
}

// The storage endpoints, built from the account name and this cloud's storage
// suffix (core.windows.net in public Azure), so no host name is hardcoded.
var tableEndpoint = 'https://${storageAccountName}.table.${environment().suffixes.storage}'

// The bootstrap the container runs. It is short on purpose: download the
// bundle as the managed identity (--auth-mode login, no keys or SAS), unpack
// it, and hand over to run.sh, which does the real work and logging. The same
// text is in azuredeploy.json.
var bootstrap = '''
set -euo pipefail
work=/tmp/astromech
mkdir -p "$work"
echo "downloading $DS_BUNDLE_BLOB from $DS_STORAGE_ACCOUNT/$DS_STORAGE_CONTAINER"
az storage blob download --auth-mode login --only-show-errors --output none \
  --account-name "$DS_STORAGE_ACCOUNT" --container-name "$DS_STORAGE_CONTAINER" \
  --name "$DS_BUNDLE_BLOB" --file "$work/bundle.tar.gz"
tar -xzf "$work/bundle.tar.gz" -C "$work"
exec bash "$work/run.sh"
'''

// --- The deploymentScript ------------------------------------------------------

resource failover 'Microsoft.Resources/deploymentScripts@2023-08-01' = {
  name: scriptName
  location: location
  kind: 'AzureCLI'
  // The script runs as this identity: az inside the container is already
  // signed in as it. What it needs is listed in samples/deployment-script/README.md.
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    azCliVersion: azCliVersion
    scriptContent: bootstrap
    // A new value makes Azure run the script again (see the top of the file).
    forceUpdateTag: forceUpdateTag
    // The longest the script may run. A failover waits up to an hour, and a
    // rerun after a pause waits again, so a day is plenty.
    timeout: 'P1D'
    // Always: delete the container and its storage as soon as the script
    // ends, whatever the result. run.sh uploads the log first, so it survives.
    cleanupPreference: 'Always'
    // How long Azure keeps the deploymentScript resource after it ends.
    retentionInterval: 'P1D'
    // Settings for the bootstrap and run.sh (DS_*) and for astromech itself
    // (ASTROMECH_*). None is a secret, so all use `value`.
    environmentVariables: [
      // Where to work.
      { name: 'DS_TENANT_ID', value: tenantId }
      { name: 'DS_SUBSCRIPTION_ID', value: subscriptionId }
      // Where the bundle is and where the logs go.
      { name: 'DS_STORAGE_ACCOUNT', value: storageAccountName }
      { name: 'DS_STORAGE_CONTAINER', value: storageContainerName }
      { name: 'DS_BUNDLE_BLOB', value: bundleBlobName }
      // The runbook's inputs.
      { name: 'DS_COSMOS_RESOURCE_GROUP', value: cosmosResourceGroup }
      { name: 'DS_COSMOS_ACCOUNT', value: cosmosAccountName }
      { name: 'DS_TARGET_REGION', value: targetRegion }
      // The approval (empty until the ADO environment check is approved).
      { name: 'DS_APPROVER', value: approver }
      { name: 'DS_APPROVAL_EVIDENCE', value: approvalEvidence }
      { name: 'DS_GATE_STAGE', value: 'failover' }
      // Names this rerun's log blob.
      { name: 'DS_FORCE_UPDATE_TAG', value: forceUpdateTag }
      // Astromech: which runbook, which run, and what it acts on.
      { name: 'ASTROMECH_RUNBOOK', value: 'samples.cli.cosmos_failover_bash_az:runbook' }
      { name: 'ASTROMECH_RUN_ID', value: runId }
      { name: 'ASTROMECH_RESOURCE', value: cosmosAccountName }
      // Astromech: state and approvals in Azure Table Storage, so they
      // outlive the script's container and a rerun resumes. The audit trail
      // goes to write-once blobs in the same storage account; the container
      // needs a retention policy (deployment-script/README.md, "Set it up once").
      { name: 'ASTROMECH_TABLE_ENDPOINT', value: tableEndpoint }
      { name: 'ASTROMECH_TABLE_NAME', value: 'astromech' }
      { name: 'ASTROMECH_APPROVALS_TABLE', value: 'astromechapprovals' }
      { name: 'ASTROMECH_AUDIT_STORE', value: 'blob' }
      { name: 'ASTROMECH_AUDIT_CONTAINER', value: 'astromech-audit' }
      // Astromech: sign in to storage as the managed identity (by client
      // id, since a container can hold more than one identity).
      { name: 'ASTROMECH_CREDENTIAL', value: 'managed-identity' }
      { name: 'ASTROMECH_CLIENT_ID', value: identity.properties.clientId }
      // Plain progress lines: the pipeline prints this log, and Azure DevOps
      // logging commands in it would act on the pipeline.
      { name: 'ASTROMECH_LOG_FORMAT', value: 'plain' }
    ]
  }
}

// --- Outputs ---------------------------------------------------------------------
// What run.sh wrote to AZ_SCRIPTS_OUTPUT_PATH. The pipeline reads these to
// decide what to do next. They only exist when the script exits 0, which it
// does for done, waiting for approval, and paused.

@description('succeeded, waiting-for-approval or paused.')
output outcome string = failover.properties.outputs.outcome

@description('The astromech run exit code: 0, 2 or 6.')
output exitCode string = failover.properties.outputs.exitCode

@description('The stage the run stopped at, if any.')
output stage string = failover.properties.outputs.stage

@description('The Astromech run id.')
output runId string = failover.properties.outputs.runId

@description('Where this rerun\'s full log is in the storage container.')
output logBlob string = failover.properties.outputs.logBlob
