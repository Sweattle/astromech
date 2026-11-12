#!/usr/bin/env bash
# Check that the account can fail over to the run's `region`. Read-only.
# Exits 1, before anything changes, if the account writes in more than one
# region (there is no single write region to move), is not in a Succeeded
# state, or has no replica in `region`. Inputs: group, account, region.
set -euo pipefail
: "${ASTROMECH_INPUT_GROUP:?set the run input group=<resource group name>}"
: "${ASTROMECH_INPUT_ACCOUNT:?set the run input account=<Cosmos DB account name>}"
: "${ASTROMECH_INPUT_REGION:?set the run input region=<region to write in>}"
norm() { local s="${1//[$' \r']/}"; echo "${s,,}"; }
show() {
    az cosmosdb show --resource-group "$ASTROMECH_INPUT_GROUP" \
        --name "$ASTROMECH_INPUT_ACCOUNT" --query "$1" --output tsv | tr -d '\r'
}
account="$ASTROMECH_INPUT_ACCOUNT"
target=$(norm "$ASTROMECH_INPUT_REGION")
current=$(norm "$(show "writeLocations[0].locationName")")
regions=()
while IFS= read -r line; do
    if [[ -n "$line" ]]; then regions+=("$(norm "$line")"); fi
done < <(show "sort_by(failoverPolicies, &failoverPriority)[].locationName")
multi=$(show "enableMultipleWriteLocations")
state=$(show "provisioningState")
echo "$account: writes in $current; regions by priority: ${regions[*]}"

problems=0
if [[ "${multi,,}" == "true" ]]; then
    echo "preflight: the account writes in several regions; there is no write region to move" >&2
    problems=1
fi
if [[ "$state" != "Succeeded" ]]; then
    echo "preflight: the account is $state, not Succeeded" >&2
    problems=1
fi
if [[ " ${regions[*]} " != *" $target "* ]]; then
    echo "preflight: the account has no replica in $target" >&2
    problems=1
fi
if (( problems )); then exit 1; fi
if [[ "$current" == "$target" ]]; then
    echo "already writing in $target: the failover stage will have nothing to do"
else
    echo "ready to move writes from $current to $target"
fi
