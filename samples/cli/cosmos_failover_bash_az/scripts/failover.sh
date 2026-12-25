#!/usr/bin/env bash
# Make the run's `region` the account's write region.
# Puts `region` first in the failover priorities and keeps the other regions in
# their current order. az waits for the failover to finish.
# Parameters: group, account, region.
#
# Run by the `failover` stage of samples/cli/cosmos_failover_bash_az/runbook.py, only
# after the run has been approved. Before it runs, the Runner runs
# write_region.sh; if the account already writes in `region`, this script is
# not run at all.
#
# This is a planned failover (a priority change): Azure moves writes over
# cleanly while both regions are up. If the write region is down, Azure advises
# a forced failover instead, which this sample does not do.

# Stop on any failed command, so a failed az call fails the stage with its code.
set -euo pipefail
# Run parameters arrive as ASTROMECH_PARAMETER_<NAME> environment variables.
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
: "${ASTROMECH_PARAMETER_ACCOUNT:?set the run parameter account=<Cosmos DB account name>}"
: "${ASTROMECH_PARAMETER_REGION:?set the run parameter region=<region to write in>}"
# "West US" and "westus" are the same region.
norm() { local s="${1//[$' \r']/}"; echo "${s,,}"; }
account="$ASTROMECH_PARAMETER_ACCOUNT"
# Passed to each az call below so the account is named once.
where=(--resource-group "$ASTROMECH_PARAMETER_GROUP" --name "$account")
target=$(norm "$ASTROMECH_PARAMETER_REGION")

# Read the regions now, not from the preflight: the run may have waited a long
# time for approval, and the regions may have changed since. Split them into
# the target (kept as Azure spells it, "West US") and the rest, in priority order.
echo "reading the regions of $account"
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

# The new order as "Region=priority" pairs: the target gets 0 (the write
# region), and every other region follows in its old order. Azure needs every
# region listed.
policies=("$first=0")
for i in "${!rest[@]}"; do policies+=("${rest[$i]}=$((i + 1))"); done
echo "failing $account over to $first: ${policies[*]}"
# az waits for Azure to finish, so when it returns 0 the failover is done.
# That can take many minutes with nothing printed, so say so; Astromech adds a
# "still running" line to the log every 30 seconds while az is quiet.
echo "waiting for Azure to finish the failover (this can take a while)"
az cosmosdb failover-priority-change "${where[@]}" \
    --failover-policies "${policies[@]}" --output none
# The Runner now runs write_region.sh again; it must print the target region,
# or the stage fails even though az exited 0.
echo "$account now writes in $first (run $ASTROMECH_RUN_ID)"
