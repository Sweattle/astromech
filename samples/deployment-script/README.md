# Cosmos DB failover in an Azure deploymentScript

This sample runs the [Cosmos DB failover runbook](../cli/cosmos_failover_bash_az/runbook.py)
with the **Astromech CLI** inside an Azure
[deploymentScript](https://learn.microsoft.com/azure/azure-resource-manager/templates/deployment-script-template):
a short-lived container that Azure starts from a template, runs a script in,
and then deletes. It uses the Astromech CLI only, not Astromech.Automation.

The same deploymentScript comes in three versions. Each is written by hand and
stands alone, and you can use any one of them:

| Version | Files |
| --- | --- |
| Bicep | [samples/bicep/cosmos-failover](../bicep/cosmos-failover/main.bicep) |
| ARM JSON | [samples/arm/cosmos-failover](../arm/cosmos-failover/azuredeploy.json) |
| Terraform (azapi provider) | [samples/terraform/cosmos-failover](../terraform/cosmos-failover) |

They take the same parameters and do the same thing. None is generated from
another, so a change to one has to be made to the others as well.

This folder holds what all three share: the script the container runs, the
script that uploads it, and the script that deploys any of the three and shows
its log. The pipeline is in [samples/pipelines](../pipelines/cosmos-failover-deployment-script.yml).

## What happens

1. The template deploys one `Microsoft.Resources/deploymentScripts` resource
   (AzureCLI kind) that runs as your **user-assigned managed identity**.
2. Its inline bootstrap downloads `bundle.tar.gz` from your storage account,
   signed in as that identity (no keys or SAS). The bundle holds the Astromech
   wheel, the runbook and [run.sh](run.sh).
3. [run.sh](run.sh) checks the tenant, keeps the az guard on, installs
   Astromech and runs the runbook.
4. On every exit, run.sh uploads the full log to
   `logs/<run id>/<time>-<forceUpdateTag>.log` in your container. Azure deletes
   the script's own storage as soon as it ends (`cleanupPreference: Always`),
   so this upload is the copy that lasts.
5. The run's outcome becomes the deployment's outputs: `succeeded`,
   `waiting-for-approval` or `paused`. Any other result fails the deployment.

The settings the brief asked for are the same in all three versions:
`cleanupPreference` is `Always`, `timeout` is `P1D`, and `retentionInterval`
is `P1D`.

## Reruns

Azure runs a deploymentScript again only when one of its properties changes.
**`forceUpdateTag` is the property to change.** Give it a new value (by
default it is the deployment time, which is new every time) and the script runs
again.

Keep the **run id** the same. Astromech keeps its ledger and approvals in
Azure Table Storage and its audit trail in write-once blobs, outside the
script's container, so a rerun with the same
run id skips the stages that are done and carries on from where the last one
stopped:

| Last outcome | Rerun does |
| --- | --- |
| `waiting-for-approval` (exit 2) | Runs the failover, if the approver identity has recorded an approval; otherwise stops at the gate again |
| `paused` (exit 6: Azure is still working on the failover) | Waits again for Azure to finish; never sends the failover twice |
| `succeeded` | Nothing: every stage is already done |

To fail back, start a **new** run id with the old region as the target.

The bundle is pinned per run: if you republish a changed runbook part way
through a run, the next rerun stops with exit 5 (see the
[exit codes](../cli/README.md#when-something-goes-wrong)).

## The approver

The approver is a person's decision in Azure DevOps. The pipeline's Approve
stage waits on an environment **Approvals** check, looks up who approved, and
records them with `astromech approve --by <approver> --evidence <build URL>`, so
the audit trail names the person. Then it deploys again, and the run carries on
past the gate.

**Two identities**, so a run can't approve its own gate:

| Identity | What it is | Approvals table |
| --- | --- | --- |
| Runner | The user-assigned managed identity the script runs as | Reads only |
| Approver | A service connection of its own, used on the pipeline agent for that one step | Writes |

Astromech checks this. If the runner identity can write approvals, every run
stops with exit 64 before doing anything. Put an Approvals check on the approver
service connection too, so no job can use it before a person approves.

Whoever deploys the template must not be able to write approvals either. A
Contributor on the storage account can read its keys, and with a key can write
any table. So keep the storage account out of the deploymentScript's resource
group, or turn off shared key access on it.

## The az guard

The guard stays on all the way through:

* [run.sh](run.sh) stops if az in the container is in any tenant but
  `tenantId`, and sets `ASTROMECH_AZ_ALLOW_TENANTS` to that tenant, so
  Astromech's guard refuses az work anywhere else before every stage.
* [deploy.sh](deploy.sh) and [publish.sh](publish.sh) do the same check on the
  machine they run on.
* The Microsoft corporate tenant is always refused, whatever you set.

## Parameters

Every account value is a parameter; nothing is hardcoded. Terraform uses the
same names in snake_case (`tenant_id`, `storage_account_name`, and so on), plus
`resource_group_name`, because a Terraform run has no `-g`.

| Parameter | Meaning | Default |
| --- | --- | --- |
| `tenantId` | Tenant to work in | required |
| `subscriptionId` | Subscription of the Cosmos DB account | required |
| `location` | Region for the script's container | the resource group's |
| `storageAccountName` | Holds the bundle, the logs, the Astromech tables and the audit container | required |
| `storageContainerName` | Blob container for the bundle and the logs | required |
| `bundleBlobName` | The bundle's blob name | `astromech/bundle.tar.gz` |
| `cosmosResourceGroup` | The Cosmos DB account's resource group | required |
| `cosmosAccountName` | The Cosmos DB account | required |
| `targetRegion` | Region to write in after the failover | required |
| `identityName` | The user-assigned managed identity | required |
| `identityResourceGroup` | Its resource group | required |
| `identitySubscriptionId` | Its subscription | `subscriptionId` |
| `runId` | The Astromech run id (1 to 40 characters) | required |
| `scriptName` | The deploymentScript's name | `astromech-cf-<runId>` |
| `forceUpdateTag` | Change it to rerun | the current time |
| `azCliVersion` | az image version | `2.63.0` |

## Set it up once

1. **The storage account.** Make a blob container for the bundle and logs, and
   the two Astromech tables:

   ```bash
   az storage container create --account-name <account> --name <container> --auth-mode login
   az storage table create --account-name <account> --name astromech --auth-mode login
   az storage table create --account-name <account> --name astromechapprovals --auth-mode login
   ```

   Then make the `astromech-audit` container and give it a retention policy, as in
   [Write-once audit container](../../docs/core-spine-components.md#write-once-audit-container).
   Without a policy, Astromech refuses to run (exit 64). Keep it separate from the
   bundle and logs container, which has to stay writable.

   For Terraform, also make a container for its state.

2. **What the runner identity needs.** Make a user-assigned managed identity and
   give it:

   | Role | On | For |
   | --- | --- | --- |
   | Storage Blob Data Contributor | the bundle and logs container | download the bundle, upload the logs |
   | Storage Blob Data Contributor | the `astromech-audit` container | write the audit trail |
   | Storage Table Data Contributor | the `astromech` table | the ledger |
   | Storage Table Data Reader | the `astromechapprovals` table | read approvals, never write them |
   | DocumentDB Account Contributor | the Cosmos DB account | read it and change its failover priorities |

3. **What the approver identity needs.** Make a second service connection
   (`astromech-approver-wif` in the pipeline), with workload identity federation
   and an Approvals check, and give its identity:

   | Role | On | For |
   | --- | --- | --- |
   | Storage Table Data Contributor | the `astromechapprovals` table | record approvals |
   | Storage Table Data Reader | the `astromech` table | read the run it approves |
   | Storage Blob Data Contributor | the `astromech-audit` container | write the audit record |

   Don't give either identity a Table role on the whole storage account: that
   would include the other's table. Azure DevOps also needs the connection to see
   a subscription; Reader on the storage account is enough.

4. **What the deployer needs.** Whoever deploys the template (you, or the
   pipeline's service connection) needs Contributor on the deploymentScript's
   resource group (Azure makes a container instance and a storage account there
   while the script runs) and Managed Identity Operator on the identity. To
   print the uploaded log, it also needs Storage Blob Data Reader on the
   container.

5. **Publish the bundle**, from the repo root, with az signed in to your own
   account:

   ```bash
   bash samples/deployment-script/publish.sh <tenant id> <storage account> <container>
   ```

## Run it

**From the pipeline:** [cosmos-failover-deployment-script.yml](../pipelines/cosmos-failover-deployment-script.yml). Fill in its
variables, make the `astromech-approvals` environment with an Approvals check
(and the same check on the approver service connection),
and choose `bicep`, `json` or `terraform` when you run it. The Run stage stops
at the gate. Once someone approves, the Approve stage records who, deploys
again, and the failover runs. Run it on the commit you published the bundle
from: `astromech approve` stops with exit 5 if its copy of the runbook differs
from the one the run began with.

**By hand, or from any shell:** [deploy.sh](deploy.sh) does what the pipeline
does: it starts the deployment without waiting, prints new log lines as they
come, and deploys again while the run is paused. Set its variables (listed at
the top of the file) and run it:

```bash
TEMPLATE_KIND=bicep RUN_ID=cf-1 ... bash samples/deployment-script/deploy.sh
# stops at the gate; once the approval is recorded, the same command again:
TEMPLATE_KIND=bicep RUN_ID=cf-1 ... bash samples/deployment-script/deploy.sh
```

deploy.sh can't record the approval, and nor can your own `az login`: Astromech
signs in to the tables only as a managed identity or a pipeline's service
connection. Without the pipeline, record it from a machine that has the
approver's managed identity, from the root of this repo:

```bash
astromech approve --runbook samples.cli.cosmos_failover_bash_az:runbook \
    --run-id cf-1 --stage failover --by alice --evidence <link> \
    --table-endpoint https://<account>.table.core.windows.net
```

Or deploy one version straight, with no live log:

```bash
az deployment group create -g <group> --template-file samples/bicep/cosmos-failover/main.bicep --parameters @my.parameters.json
az deployment group create -g <group> --template-file samples/arm/cosmos-failover/azuredeploy.json --parameters @my.parameters.json
terraform -chdir=samples/terraform/cosmos-failover init -backend-config=...   # see versions.tf there
terraform -chdir=samples/terraform/cosmos-failover apply -var-file=my.tfvars
```

## The logs

* **Live:** while the script runs, deploy.sh reads its log every 15 seconds
  (`az deployment-scripts show-log`) and prints only what is new. Terraform's
  `apply` waits until it's done, so deploy.sh runs it in the background and
  reads the log the same way.
* **Kept:** `logs/<run id>/` in your container, one blob per rerun. deploy.sh
  prints the end of it once the script finishes, because Azure deletes the
  script's own copy of the log as soon as it ends.

## Files

| File | What it is |
| --- | --- |
| [../bicep/cosmos-failover/main.bicep](../bicep/cosmos-failover/main.bicep) | The deploymentScript, in Bicep |
| [../arm/cosmos-failover/azuredeploy.json](../arm/cosmos-failover/azuredeploy.json) | The same, in ARM JSON (with comments: deploy it with az or Azure PowerShell, not the portal editor) |
| [../terraform/cosmos-failover/](../terraform/cosmos-failover) | The same, in Terraform with the azapi provider |
| [run.sh](run.sh) | What the container runs: tenant check, install, run, upload the log |
| [publish.sh](publish.sh) | Builds the bundle and uploads it to storage |
| [deploy.sh](deploy.sh) | Deploys any version, prints the live log, reruns while paused |
| [../pipelines/cosmos-failover-deployment-script.yml](../pipelines/cosmos-failover-deployment-script.yml) | The sample Azure DevOps pipeline, with the approval stage |

## Limits

* A pipeline sign-in token lasts about an hour. A failover that keeps one az
  or Terraform call waiting longer than that may lose its sign-in. deploy.sh
  checks on the deployment every few seconds rather than in one long call, but
  `terraform apply` is one long call.
* The container needs internet access to install Astromech's dependencies from
  PyPI.
* Finish any run that is part way through before you move from an older version
  of this sample, which kept the audit trail in the `astromechaudit` table: a
  run's trail does not move between stores.
* The table endpoint in the Terraform version uses public Azure's storage
  suffix; the templates read it from the cloud they deploy to.
