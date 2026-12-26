#!/usr/bin/env bash
# Check that the account can fail over to the run's `region`. Read-only.
# Exits 1, before anything changes, if the account writes in more than one
# region (there is no single write region to move), is not in a Succeeded
# state, or has no replica in `region`. Parameters: group, account, region.
#
# Run by the `preflight` stage of samples/cli/cosmos_failover_bash_az/runbook.py. It only
# reads the account, so the Runner can always run it again safely.

# Stop on any failed command, unset variable or failed pipe.
set -euo pipefail
# Astromech hands each run parameter (--parameter group=...) to the script as an
# environment variable named ASTROMECH_PARAMETER_<NAME>. Stop early if one is missing.
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
: "${ASTROMECH_PARAMETER_ACCOUNT:?set the run parameter account=<Cosmos DB account name>}"
: "${ASTROMECH_PARAMETER_REGION:?set the run parameter region=<region to write in>}"
# Azure shows "West US"; people type "westus". Drop spaces (and the \r that
# az adds on Windows) and lower-case, so both compare as the same region.
norm() { local s="${1//[$' \r']/}"; echo "${s,,}"; }
# One read-only `az cosmosdb show` call, picking out a single field with a
# JMESPath --query. tsv output prints plain values, one per line.
show() {
    az cosmosdb show --resource-group "$ASTROMECH_PARAMETER_GROUP" \
        --name "$ASTROMECH_PARAMETER_ACCOUNT" --query "$1" --output tsv | tr -d '\r'
}
account="$ASTROMECH_PARAMETER_ACCOUNT"
target=$(norm "$ASTROMECH_PARAMETER_REGION")
# writeLocations[0] is the region that takes writes today.
current=$(norm "$(show "writeLocations[0].locationName")")
# failoverPolicies lists every region the account replicates to, with a
# priority; sorted by priority, the first is the write region.
regions=()
while IFS= read -r line; do
    if [[ -n "$line" ]]; then regions+=("$(norm "$line")"); fi
done < <(show "sort_by(failoverPolicies, &failoverPriority)[].locationName")
multi=$(show "enableMultipleWriteLocations")
state=$(show "provisioningState")
echo "$account: writes in $current; regions by priority: ${regions[*]}"

# Report every reason the failover cannot go ahead, not just the first.
problems=0
# A multi-write account already writes everywhere: there is no write region to move.
if [[ "${multi,,}" == "true" ]]; then
    echo "preflight: the account writes in several regions; there is no write region to move" >&2
    problems=1
fi
# Don't start a failover while the account is busy with another change.
if [[ "$state" != "Succeeded" ]]; then
    echo "preflight: the account is $state, not Succeeded" >&2
    problems=1
fi
# The target must already hold a replica; a failover doesn't add regions.
if [[ " ${regions[*]} " != *" $target "* ]]; then
    echo "preflight: the account has no replica in $target" >&2
    problems=1
fi
# Exit 1 fails the stage, so the run stops before anyone is asked to approve.
if (( problems )); then exit 1; fi
# Not a problem: the failover stage's check will see this and skip the work.
if [[ "$current" == "$target" ]]; then
    echo "already writing in $target: the failover stage will have nothing to do"
else
    echo "ready to move writes from $current to $target"
fi
