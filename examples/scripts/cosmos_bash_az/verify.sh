#!/usr/bin/env bash
# Check that the account writes in the run's `region` and is healthy. Read-only.
# Exits 1 if not. Inputs: group, account, region.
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
state=$(show "provisioningState")
echo "$account: writes in $current, $state"
if [[ "$current" != "$target" ]]; then
    echo "verify: $account writes in $current, not $target" >&2
    exit 1
fi
if [[ "$state" != "Succeeded" ]]; then
    echo "verify: $account is $state, not Succeeded" >&2
    exit 1
fi
