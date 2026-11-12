#!/usr/bin/env bash
# Print the account's write region, without spaces, in lower case (westus).
# Used as the failover stage's check. Inputs: group, account.
set -euo pipefail
: "${ASTROMECH_INPUT_GROUP:?set the run input group=<resource group name>}"
: "${ASTROMECH_INPUT_ACCOUNT:?set the run input account=<Cosmos DB account name>}"
region=$(az cosmosdb show --resource-group "$ASTROMECH_INPUT_GROUP" \
    --name "$ASTROMECH_INPUT_ACCOUNT" --query "writeLocations[0].locationName" --output tsv)
region="${region//[$' \r']/}"
echo "${region,,}"
