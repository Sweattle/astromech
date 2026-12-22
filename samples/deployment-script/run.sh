#!/usr/bin/env bash
# run.sh: the work a Cosmos DB failover deploymentScript does.
#
# Runs inside the Azure deploymentScript container (AzureCLI kind), where az is
# already signed in as the template's user-assigned managed identity. The
# template's short inline bootstrap downloads the bundle that publish.sh made
# from the storage account, unpacks it, and starts this script from the
# bundle's root folder. The bundle holds:
#
#   run.sh                       this script
#   wheel/astromech_runner-*.whl the Astromech CLI
#   samples/...                 the cosmos_failover_bash_az runbook and scripts
#
# What it does, in order:
#   1. Copies everything it prints to a log file, and on every exit (success,
#      failure or a kill) uploads that log to the storage account. With
#      cleanupPreference Always, Azure deletes the script's own storage when
#      the script ends, so this upload is the copy of the log that lasts.
#   2. Checks that az is in the tenant the template was given, and turns on
#      Astromech's az guard for that tenant only.
#   3. Installs Astromech from the wheel into a virtual environment.
#   4. If the template was given an approver (from the Azure DevOps environment
#      approval), records the approval for the gated stage.
#   5. Runs the runbook with a fixed run id. The ledger lives in Azure Table
#      Storage and the audit trail in blobs, so a rerun (a new forceUpdateTag) skips the
#      finished stages and carries on from where the last one stopped.
#   6. Writes the run's outcome to the deploymentScript outputs, so the
#      pipeline can tell "waiting for approval" and "paused" from "done".
#
# All settings arrive as environment variables set by the template
# (environmentVariables in main.bicep, azuredeploy.json or the Terraform main.tf). DS_* ones are for
# this script; ASTROMECH_* ones are read by the astromech command itself.

# -e: stop on a failed command. -u: an unset variable is an error.
# -o pipefail: a pipeline fails if any part fails.
set -euo pipefail

# --- Settings from the template ---------------------------------------------
# ${VAR:?message} stops the script with that message if VAR is unset or empty,
# so a template that forgot a setting fails at once with a clear reason.
: "${DS_TENANT_ID:?the template must set DS_TENANT_ID (the tenant to work in)}"
: "${DS_SUBSCRIPTION_ID:?the template must set DS_SUBSCRIPTION_ID}"
: "${DS_STORAGE_ACCOUNT:?the template must set DS_STORAGE_ACCOUNT}"
: "${DS_STORAGE_CONTAINER:?the template must set DS_STORAGE_CONTAINER}"
: "${DS_COSMOS_RESOURCE_GROUP:?the template must set DS_COSMOS_RESOURCE_GROUP}"
: "${DS_COSMOS_ACCOUNT:?the template must set DS_COSMOS_ACCOUNT}"
: "${DS_TARGET_REGION:?the template must set DS_TARGET_REGION}"
: "${ASTROMECH_RUN_ID:?the template must set ASTROMECH_RUN_ID}"
# Optional: empty means "no approval to record on this run".
approver="${DS_APPROVER:-}"
evidence="${DS_APPROVAL_EVIDENCE:-}"
# The stage whose approval gate the approver signs off. The Cosmos runbook has
# one gate, on `failover`.
gate_stage="${DS_GATE_STAGE:-failover}"
# Names this rerun in the log blob's name, so each rerun keeps its own log.
tag="${DS_FORCE_UPDATE_TAG:-none}"

# The bundle's root: the folder this script is in. Astromech finds the runbook
# (samples.cli.cosmos_failover_bash_az) relative to the current folder.
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$root"

# --- 1. Keep a copy of the log, and upload it on every exit -----------------
log_file="$root/run.log"
# Where the log goes in the storage account: one folder per run id, one blob
# per rerun. The time comes first so the blobs list in the order they ran.
log_blob="logs/${ASTROMECH_RUN_ID}/$(date -u +%Y%m%dT%H%M%SZ)-${tag}.log"

# Save the container's own stdout and stderr as fd 3 and 4 before redirecting,
# so the exit handler can put them back.
exec 3>&1 4>&2
# From here on, everything printed goes through tee: to the deploymentScript
# log (which the pipeline reads live) and to $log_file.
exec > >(tee -a "$log_file") 2>&1
tee_pid=$!

# Filled in once the run has finished; written to the outputs on exit.
outcome="not-started"
run_exit=""
stage=""

on_exit() {
    # The script's own exit code, kept so this handler doesn't change it.
    local code=$?
    # Write the outputs first. The deployment only shows them when the script
    # exits 0, but writing them costs nothing. AZ_SCRIPTS_OUTPUT_PATH is set by
    # Azure: a JSON object written there becomes properties.outputs.
    if [[ -n "${AZ_SCRIPTS_OUTPUT_PATH:-}" ]]; then
        printf '{"outcome":"%s","exitCode":"%s","stage":"%s","runId":"%s","logBlob":"%s"}\n' \
            "$outcome" "$run_exit" "$stage" "$ASTROMECH_RUN_ID" "$log_blob" \
            > "$AZ_SCRIPTS_OUTPUT_PATH" || true
    fi
    echo "run.sh is exiting with code $code; uploading the log to $DS_STORAGE_ACCOUNT/$DS_STORAGE_CONTAINER/$log_blob"
    # Put stdout and stderr back and wait for tee, so every line is in the
    # file before it is uploaded.
    exec 1>&3 2>&4
    wait "$tee_pid" 2>/dev/null || true
    # --auth-mode login: sign in to storage as the managed identity (it needs
    # Storage Blob Data Contributor on the container). No keys anywhere.
    # A failed upload is reported but doesn't hide the script's real exit code.
    az storage blob upload --auth-mode login --only-show-errors --output none \
        --account-name "$DS_STORAGE_ACCOUNT" --container-name "$DS_STORAGE_CONTAINER" \
        --name "$log_blob" --file "$log_file" --overwrite \
        || echo "could not upload the log to $log_blob" >&2
    exit "$code"
}
# EXIT runs on every way out of the script, including a failed command under
# set -e. TERM is what Azure sends when the script hits its timeout.
trap on_exit EXIT
trap 'exit 143' TERM

echo "Astromech Cosmos DB failover, run $ASTROMECH_RUN_ID (forceUpdateTag $tag)"

# --- 2. Check the tenant, and keep the az guard on ---------------------------
# az is signed in as the managed identity. Make sure that identity is in the
# tenant the template named before touching anything. (The guard below checks
# this again, before every az stage.)
actual_tenant="$(az account show --query tenantId --output tsv)"
if [[ "${actual_tenant,,}" != "${DS_TENANT_ID,,}" ]]; then
    echo "az is in tenant $actual_tenant, but the template says $DS_TENANT_ID; stopping" >&2
    exit 1
fi
# Work in the subscription the template named. The Cosmos commands in the
# runbook's scripts use whatever subscription az has selected.
az account set --subscription "$DS_SUBSCRIPTION_ID"
# The az guard (astromech.azguard) runs before every az stage. Allowing only
# this tenant means az work anywhere else is refused, and the Microsoft
# corporate tenant is always refused, whatever is set here.
export ASTROMECH_AZ_ALLOW_TENANTS="$DS_TENANT_ID"

# --- 3. Install Astromech ----------------------------------------------------
# Install into a virtual environment so nothing touches the Python that az
# itself runs on. Some az images ship Python without venv or pip, so if making
# the environment fails, install pip with the image's package manager (tdnf on
# Azure Linux images, apk on the older Alpine ones) and try once more.
venv="$root/.venv"
if ! python3 -m venv "$venv" 2>/dev/null; then
    echo "python3 -m venv failed; installing pip and trying again"
    rm -rf "$venv"
    if command -v tdnf >/dev/null; then
        tdnf install -y --quiet python3-pip
    elif command -v apk >/dev/null; then
        apk add --no-cache --quiet py3-pip
    fi
    python3 -m venv "$venv"
fi
# The wheel's own dependencies (azure-identity, azure-data-tables,
# azure-storage-blob) come from PyPI, so the container needs internet access.
# They are the exact versions in the lockfile, and pip refuses any file whose
# hash doesn't match it. Then the wheel, with nothing more pulled in.
"$venv/bin/python" -m pip install --quiet --disable-pip-version-check \
    --require-hashes -r "$root/requirements.txt"
"$venv/bin/python" -m pip install --quiet --disable-pip-version-check --no-deps "$root"/wheel/*.whl
# Put the venv first on PATH, so `astromech` is the one just installed.
export PATH="$venv/bin:$PATH"

# --- 4. Record the approval, if there is one ---------------------------------
# The person who approved the Azure DevOps environment check is passed in by
# the pipeline as the template's `approver` parameter. Recording it twice is
# harmless (the second time says "already-approved"), so a rerun that still
# carries the approver is fine.
if [[ -n "$approver" ]]; then
    echo "recording approval of stage $gate_stage by $approver"
    approve_args=(--stage "$gate_stage" --by "$approver")
    if [[ -n "$evidence" ]]; then approve_args+=(--evidence "$evidence"); fi
    astromech approve "${approve_args[@]}"
fi

# --- 5. Run the runbook -------------------------------------------------------
# The same inputs on every rerun: Astromech checks that a run keeps its inputs.
# --result-file saves the outcome as JSON, read just below.
result_file="$root/result.json"
set +e   # astromech's exit code is the answer here, not a reason to stop
astromech run \
    --input "group=$DS_COSMOS_RESOURCE_GROUP" \
    --input "account=$DS_COSMOS_ACCOUNT" \
    --input "region=$DS_TARGET_REGION" \
    --result-file "$result_file"
run_exit=$?
set -e

# --- 6. Report the outcome ---------------------------------------------------
# Read outcome and stage from the result file with Python (always here, since
# az runs on it), so this works without jq.
if [[ -f "$result_file" ]]; then
    outcome="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("outcome") or "")' "$result_file")"
    stage="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("stage") or "")' "$result_file")"
fi
echo "astromech run ended: exit $run_exit, outcome ${outcome:-unknown}, stage ${stage:-none}"

# Exit codes: 0 done, 2 waiting for approval, 6 paused (Azure still working).
# None of those is a failure, so the script exits 0 and the pipeline reads the
# outcome from the outputs. Anything else (1 failed, 3 needs a look, 4 busy,
# 5 runbook changed, 64 bad request) fails the deployment with that code.
case "$run_exit" in
    0|2|6) exit 0 ;;
    *) exit "$run_exit" ;;
esac
