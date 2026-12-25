#!/usr/bin/env bash
# Print the account's write region, without spaces, in lower case (westus).
# Used as the failover stage's check. Parameters: group, account.
#
# How a check works: the Runner runs this before failover.sh and compares the
# last line it prints with the stage's `want` (the run's `region` parameter, also
# written as "westus"). If they already match, the failover is skipped, so
# running the runbook twice never fails over twice. After the failover exits
# 0, the Runner runs this again, and the stage only passes if it now prints the
# target region.
set -euo pipefail
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
: "${ASTROMECH_PARAMETER_ACCOUNT:?set the run parameter account=<Cosmos DB account name>}"
# Read-only: writeLocations[0] is the region that takes writes.
region=$(az cosmosdb show --resource-group "$ASTROMECH_PARAMETER_GROUP" \
    --name "$ASTROMECH_PARAMETER_ACCOUNT" --query "writeLocations[0].locationName" --output tsv)
# Drop spaces (and Windows' \r) and lower-case it, the same form as `want`.
region="${region//[$' \r']/}"
echo "${region,,}"
