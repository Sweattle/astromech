#!/usr/bin/env bash
# deploy.sh: deploy the failover deploymentScript, show its log live, and
# rerun it while Astromech reports "paused".
#
# Used by azure-pipelines.yml, inside an AzureCLI@2 task (so az is already
# signed in as the pipeline's service connection). It also works by hand after
# `az login`. It runs one of the three versions of the sample:
#
#   TEMPLATE_KIND=bicep      samples/bicep/cosmos-failover/main.bicep
#   TEMPLATE_KIND=json       samples/arm/cosmos-failover/azuredeploy.json
#   TEMPLATE_KIND=terraform  samples/terraform/cosmos-failover/
#
# What it does:
#   1. Checks az is in the tenant you named, and never the Microsoft corporate
#      tenant: the same rule as Astromech's az guard.
#   2. Starts the deployment without waiting for it. (Terraform has no
#      "no wait", so `terraform apply` runs in the background instead.)
#   3. While it runs, reads the deploymentScript's log every POLL_SECONDS and
#      prints only the lines that are new since the last read.
#   4. When it ends, prints the rest of the log from the copy run.sh uploaded
#      to storage (Azure deletes the script's own copy at once, because
#      cleanupPreference is Always).
#   5. Reads the outcome from the deployment's outputs:
#        succeeded             done; exit 0
#        waiting-for-approval  set the `outcome` output variable; exit 0, so
#                              the pipeline's Approve stage can run
#        paused                Azure is still working on the failover: deploy
#                              again with a new forceUpdateTag, up to
#                              MAX_PAUSES times
#      A failed deployment (any other astromech exit code) exits 1.
#
# Settings, all from environment variables (the pipeline's variables):
#   TEMPLATE_KIND, TENANT_ID, SUBSCRIPTION_ID, RESOURCE_GROUP (where the
#   deploymentScript goes), STORAGE_ACCOUNT, STORAGE_CONTAINER,
#   COSMOS_RESOURCE_GROUP, COSMOS_ACCOUNT, TARGET_REGION, IDENTITY_NAME,
#   IDENTITY_RESOURCE_GROUP, RUN_ID.
#   Optional: APPROVER, APPROVAL_EVIDENCE, BUNDLE_BLOB, MAX_PAUSES (4),
#   POLL_SECONDS (15), TAG_PREFIX (a label for forceUpdateTag).
#   Terraform only: TF_STATE_RESOURCE_GROUP (the storage account's group) and
#   TF_STATE_CONTAINER.

set -euo pipefail

# --- Settings -----------------------------------------------------------------------
# ${VAR:?message} stops with that message if a setting is missing.
kind="${TEMPLATE_KIND:?set TEMPLATE_KIND to bicep, json or terraform}"
: "${TENANT_ID:?set TENANT_ID}"
: "${SUBSCRIPTION_ID:?set SUBSCRIPTION_ID}"
: "${RESOURCE_GROUP:?set RESOURCE_GROUP (where the deploymentScript goes)}"
: "${STORAGE_ACCOUNT:?set STORAGE_ACCOUNT}"
: "${STORAGE_CONTAINER:?set STORAGE_CONTAINER}"
: "${COSMOS_RESOURCE_GROUP:?set COSMOS_RESOURCE_GROUP}"
: "${COSMOS_ACCOUNT:?set COSMOS_ACCOUNT}"
: "${TARGET_REGION:?set TARGET_REGION}"
: "${IDENTITY_NAME:?set IDENTITY_NAME}"
: "${IDENTITY_RESOURCE_GROUP:?set IDENTITY_RESOURCE_GROUP}"
: "${RUN_ID:?set RUN_ID}"
approver="${APPROVER:-}"
evidence="${APPROVAL_EVIDENCE:-}"
bundle_blob="${BUNDLE_BLOB:-astromech/bundle.tar.gz}"
max_pauses="${MAX_PAUSES:-4}"
poll="${POLL_SECONDS:-15}"
tag_prefix="${TAG_PREFIX:-manual}"
# The deploymentScript's name, the same default as the templates use.
script_name="astromech-cf-${RUN_ID}"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The three versions of the template live in their own folders beside this one.
samples="$(cd "$here/.." && pwd)"
tf_dir="$samples/terraform/cosmos-failover"
# Scratch space for the Terraform log and the downloaded log blob.
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT

# Inside Azure DevOps (TF_BUILD is set), set an output variable the next
# stage can read. Outside it, just print the value.
set_output() {
    if [[ -n "${TF_BUILD:-}" ]]; then
        echo "##vso[task.setvariable variable=$1;isOutput=true]$2"
    else
        echo "$1=$2"
    fi
}

# --- 1. The tenant check -------------------------------------------------------------
# The same rule as astromech.azguard: never the Microsoft corporate tenant,
# and only the tenant you named. `az account show` reads az's local sign-in.
corp_tenant="72f988bf-86f1-41af-91ab-2d7cd011db47"
signed_in_tenant="$(az account show --query tenantId --output tsv)"
if [[ "${signed_in_tenant,,}" == "$corp_tenant" ]]; then
    echo "##[error]az is signed in to the Microsoft corporate tenant; Astromech never works there" >&2
    exit 1
fi
if [[ "${signed_in_tenant,,}" != "${TENANT_ID,,}" ]]; then
    echo "##[error]az is in tenant $signed_in_tenant, not $TENANT_ID; stopping" >&2
    exit 1
fi
az account set --subscription "$SUBSCRIPTION_ID"

# --- The live log -----------------------------------------------------------------------
# How much of this rerun's log has been printed so far, in characters.
printed=0

# Print whatever is new in the text given as $1 (the whole log so far).
print_new() {
    local text="$1"
    # A shorter log than before means a fresh one: start again from the top.
    if (( ${#text} < printed )); then printed=0; fi
    if (( ${#text} > printed )); then
        printf '%s' "${text:printed}"
        # End on a new line, so the next part doesn't run into this one.
        [[ "${text: -1}" == $'\n' ]] || echo
        printed=${#text}
    fi
}

# Read the deploymentScript's log from Azure and print the new part. Only
# once the resource carries this rerun's forceUpdateTag: before that, Azure
# still holds the last rerun's log. Errors (the resource isn't there yet, or
# its container is already cleaned up) are ignored; the next read tries again.
poll_log() {
    local tag="$1" current text
    current="$(az deployment-scripts show --resource-group "$RESOURCE_GROUP" --name "$script_name" \
        --query properties.forceUpdateTag --output tsv 2>/dev/null || true)"
    [[ "$current" == "$tag" ]] || return 0
    text="$(az deployment-scripts show-log --resource-group "$RESOURCE_GROUP" --name "$script_name" \
        --query log --output tsv 2>/dev/null || true)"
    if [[ -n "$text" ]]; then print_new "$text"$'\n'; fi
}

# After the script ends: print the rest from the copy run.sh uploaded. $1 is
# the blob name from the outputs; if it is empty (a failed deployment has no
# outputs), take the newest log blob of this run.
print_rest_from_storage() {
    local blob="$1"
    if [[ -z "$blob" ]]; then
        blob="$(az storage blob list --auth-mode login --only-show-errors \
            --account-name "$STORAGE_ACCOUNT" --container-name "$STORAGE_CONTAINER" \
            --prefix "logs/$RUN_ID/" --query "sort_by([], &name)[-1].name" --output tsv 2>/dev/null || true)"
    fi
    [[ -n "$blob" ]] || { echo "no uploaded log found for run $RUN_ID"; return 0; }
    if az storage blob download --auth-mode login --only-show-errors --output none \
        --account-name "$STORAGE_ACCOUNT" --container-name "$STORAGE_CONTAINER" \
        --name "$blob" --file "$scratch/run.log" 2>/dev/null; then
        print_new "$(cat "$scratch/run.log")"$'\n'
        echo "full log: $STORAGE_ACCOUNT/$STORAGE_CONTAINER/$blob"
    else
        echo "could not read the uploaded log $blob"
    fi
}

# --- 2 to 4. One deployment ---------------------------------------------------------------
# Deploys once with forceUpdateTag $1, shows the log while it runs, and sets
# `outcome` and `log_blob` from the outputs. Returns 1 if the deployment failed.
outcome=""
log_blob=""
deploy_once() {
    local tag="$1" state pid rc
    printed=0

    if [[ "$kind" == "terraform" ]]; then
        # Terraform reads its variables from TF_VAR_<name> environment variables.
        export TF_VAR_tenant_id="$TENANT_ID" TF_VAR_subscription_id="$SUBSCRIPTION_ID"
        export TF_VAR_resource_group_name="$RESOURCE_GROUP"
        export TF_VAR_storage_account_name="$STORAGE_ACCOUNT" TF_VAR_storage_container_name="$STORAGE_CONTAINER"
        export TF_VAR_bundle_blob_name="$bundle_blob"
        export TF_VAR_cosmos_resource_group="$COSMOS_RESOURCE_GROUP" TF_VAR_cosmos_account_name="$COSMOS_ACCOUNT"
        export TF_VAR_target_region="$TARGET_REGION"
        export TF_VAR_identity_name="$IDENTITY_NAME" TF_VAR_identity_resource_group="$IDENTITY_RESOURCE_GROUP"
        export TF_VAR_run_id="$RUN_ID" TF_VAR_approver="$approver" TF_VAR_approval_evidence="$evidence"
        export TF_VAR_force_update_tag="$tag"
        # apply waits until the script ends, so run it in the background and
        # read the log while it waits. Its own output goes to a file, printed
        # once it's done.
        terraform -chdir="$tf_dir" apply -auto-approve -input=false -no-color \
            > "$scratch/terraform.log" 2>&1 &
        pid=$!
        # kill -0 only asks whether the process is still running.
        while kill -0 "$pid" 2>/dev/null; do
            poll_log "$tag"
            sleep "$poll"
        done
        # `wait` returns apply's exit code. `|| rc=$?` keeps set -e from stopping here.
        rc=0; wait "$pid" || rc=$?
        poll_log "$tag"
        echo "----- terraform apply (exit $rc) -----"
        cat "$scratch/terraform.log"
        if (( rc != 0 )); then
            print_rest_from_storage ""
            return 1
        fi
        outcome="$(terraform -chdir="$tf_dir" output -raw outcome)"
        log_blob="$(terraform -chdir="$tf_dir" output -raw logBlob)"
    else
        local template="$samples/bicep/cosmos-failover/main.bicep"
        [[ "$kind" == "json" ]] && template="$samples/arm/cosmos-failover/azuredeploy.json"
        # One deployment name per rerun, so the deployment history keeps them all.
        local deployment="astromech-cf-${RUN_ID}-${tag}"
        deployment="${deployment:0:64}"   # deployment names are at most 64 characters
        # --no-wait: start it and come straight back, so the log can be read live.
        az deployment group create --no-wait \
            --resource-group "$RESOURCE_GROUP" --name "$deployment" --template-file "$template" \
            --parameters \
                tenantId="$TENANT_ID" subscriptionId="$SUBSCRIPTION_ID" \
                storageAccountName="$STORAGE_ACCOUNT" storageContainerName="$STORAGE_CONTAINER" \
                bundleBlobName="$bundle_blob" \
                cosmosResourceGroup="$COSMOS_RESOURCE_GROUP" cosmosAccountName="$COSMOS_ACCOUNT" \
                targetRegion="$TARGET_REGION" \
                identityName="$IDENTITY_NAME" identityResourceGroup="$IDENTITY_RESOURCE_GROUP" \
                runId="$RUN_ID" approver="$approver" approvalEvidence="$evidence" \
                forceUpdateTag="$tag"
        # Poll until the deployment reaches an end state.
        while :; do
            poll_log "$tag"
            state="$(az deployment group show --resource-group "$RESOURCE_GROUP" --name "$deployment" \
                --query properties.provisioningState --output tsv 2>/dev/null || echo Unknown)"
            case "$state" in
                Succeeded|Failed|Canceled) break ;;
            esac
            sleep "$poll"
        done
        poll_log "$tag"
        if [[ "$state" != "Succeeded" ]]; then
            print_rest_from_storage ""
            echo "##[error]deployment $deployment ended $state:"
            az deployment group show --resource-group "$RESOURCE_GROUP" --name "$deployment" \
                --query properties.error --output json || true
            return 1
        fi
        outcome="$(az deployment group show --resource-group "$RESOURCE_GROUP" --name "$deployment" \
            --query properties.outputs.outcome.value --output tsv)"
        log_blob="$(az deployment group show --resource-group "$RESOURCE_GROUP" --name "$deployment" \
            --query properties.outputs.logBlob.value --output tsv)"
    fi
    print_rest_from_storage "$log_blob"
}

if [[ "$kind" == "terraform" ]]; then
    # One state file per run id, in the same storage account, signed in with
    # Azure AD (use_azuread_auth in versions.tf).
    : "${TF_STATE_RESOURCE_GROUP:?set TF_STATE_RESOURCE_GROUP (the resource group of the storage account)}"
    : "${TF_STATE_CONTAINER:?set TF_STATE_CONTAINER (the blob container for Terraform state)}"
    terraform -chdir="$tf_dir" init -input=false -no-color \
        -backend-config="tenant_id=$TENANT_ID" \
        -backend-config="subscription_id=$SUBSCRIPTION_ID" \
        -backend-config="resource_group_name=$TF_STATE_RESOURCE_GROUP" \
        -backend-config="storage_account_name=$STORAGE_ACCOUNT" \
        -backend-config="container_name=$TF_STATE_CONTAINER" \
        -backend-config="key=astromech-cf-$RUN_ID.tfstate"
fi

# --- 5. Deploy, and deploy again while paused ------------------------------------------------
for (( attempt = 1; attempt <= max_pauses + 1; attempt++ )); do
    # A new forceUpdateTag every time, so Azure always runs the script again.
    tag="${tag_prefix}-${attempt}-$(date -u +%Y%m%d%H%M%S)"
    echo "##[section]deploying the failover script ($kind), run $RUN_ID, forceUpdateTag $tag"
    if ! deploy_once "$tag"; then
        set_output outcome failed
        exit 1
    fi
    echo "outcome: $outcome"
    set_output outcome "$outcome"
    case "$outcome" in
        succeeded)
            echo "the failover run is done"
            exit 0 ;;
        waiting-for-approval)
            echo "the run is waiting for approval of the failover stage"
            exit 0 ;;
        paused)
            echo "Azure is still working on the failover; deploying again to keep waiting" ;;
        *)
            echo "##[error]unexpected outcome '$outcome'"
            exit 1 ;;
    esac
done
echo "##[error]still paused after $max_pauses reruns; run the pipeline again with the same run id to keep waiting"
exit 1
