#!/usr/bin/env bash
# Check that the account writes in the run's `region` and is healthy. Read-only.
# Exits 1 if not. Parameters: group, account, region.
#
# Run by the `verify` stage of samples/cli/cosmos_failover_bash_az/runbook.py, after the
# failover. The failover stage already checked the write region; this also
# checks that the account settled back into a healthy state, and gives the run
# a separate, read-only record of the end result.
set -euo pipefail
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
: "${ASTROMECH_PARAMETER_ACCOUNT:?set the run parameter account=<Cosmos DB account name>}"
: "${ASTROMECH_PARAMETER_REGION:?set the run parameter region=<region to write in>}"
# "West US" and "westus" are the same region.
norm() { local s="${1//[$' \r']/}"; echo "${s,,}"; }
# One read-only az call per field, picked out with --query.
show() {
    az cosmosdb show --resource-group "$ASTROMECH_PARAMETER_GROUP" \
        --name "$ASTROMECH_PARAMETER_ACCOUNT" --query "$1" --output tsv | tr -d '\r'
}
account="$ASTROMECH_PARAMETER_ACCOUNT"
target=$(norm "$ASTROMECH_PARAMETER_REGION")
current=$(norm "$(show "writeLocations[0].locationName")")
state=$(show "provisioningState")
# This line goes on the stage's audit record as the evidence of the end state.
echo "$account: writes in $current, $state"
# Writes go to the wrong region: fail the stage.
if [[ "$current" != "$target" ]]; then
    echo "verify: $account writes in $current, not $target" >&2
    exit 1
fi
# The account is still busy or unhealthy: fail the stage.
if [[ "$state" != "Succeeded" ]]; then
    echo "verify: $account is $state, not Succeeded" >&2
    exit 1
fi
