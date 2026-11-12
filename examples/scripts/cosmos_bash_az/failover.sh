#!/usr/bin/env bash
# Make the run's `region` the account's write region.
# Puts `region` first in the failover priorities and keeps the other regions in
# their current order. az waits for the failover to finish.
# Inputs: group, account, region.
set -euo pipefail
: "${ASTROMECH_INPUT_GROUP:?set the run input group=<resource group name>}"
: "${ASTROMECH_INPUT_ACCOUNT:?set the run input account=<Cosmos DB account name>}"
: "${ASTROMECH_INPUT_REGION:?set the run input region=<region to write in>}"
norm() { local s="${1//[$' \r']/}"; echo "${s,,}"; }
account="$ASTROMECH_INPUT_ACCOUNT"
where=(--resource-group "$ASTROMECH_INPUT_GROUP" --name "$account")
target=$(norm "$ASTROMECH_INPUT_REGION")

first=""
rest=()
while IFS= read -r name; do
    name="${name%$'\r'}"
    if [[ -z "$name" ]]; then continue; fi
    if [[ "$(norm "$name")" == "$target" ]]; then first="$name"; else rest+=("$name"); fi
done < <(az cosmosdb show "${where[@]}" \
    --query "sort_by(failoverPolicies, &failoverPriority)[].locationName" --output tsv)
if [[ -z "$first" ]]; then
    echo "the account has no replica in $target" >&2
    exit 1
fi

policies=("$first=0")
for i in "${!rest[@]}"; do policies+=("${rest[$i]}=$((i + 1))"); done
echo "failing $account over to $first: ${policies[*]}"
az cosmosdb failover-priority-change "${where[@]}" \
    --failover-policies "${policies[@]}" --output none
echo "$account now writes in $first (run $ASTROMECH_RUN_ID)"
