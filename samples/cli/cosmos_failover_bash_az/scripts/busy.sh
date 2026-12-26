#!/usr/bin/env bash
# Say whether the account is in the middle of a change: prints busy or idle.
# Used as the failover stage's busy check. Parameters: group, account.
#
# Why it exists: `az cosmosdb failover-priority-change` can run for a long
# time. If the worker dies while az is waiting, the next run finds the failover
# stage "started, never finished" and must not simply run it again. It runs
# this script instead. "busy" means Azure is still working on the account, so
# the run waits and looks again. "idle" means nothing is in flight, and the
# stage's check (write_region.sh) then says whether the failover landed.
#
# This only reads. The last line it prints must be exactly busy or idle.
set -euo pipefail
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
: "${ASTROMECH_PARAMETER_ACCOUNT:?set the run parameter account=<Cosmos DB account name>}"
# Read-only: ask Azure for the account's state.
state=$(az cosmosdb show --resource-group "$ASTROMECH_PARAMETER_GROUP" \
    --name "$ASTROMECH_PARAMETER_ACCOUNT" --query "provisioningState" --output tsv)
# Drop Windows' \r, if any.
state="${state//$'\r'/}"
# Show the state in the log, then give the answer on the last line.
echo "the account is $state"
# Succeeded, Failed and Canceled all mean Azure has stopped working on the
# account. Anything else (Updating, ...) is a change still in flight.
case "$state" in
    Succeeded|Failed|Canceled) echo idle ;;
    *) echo busy ;;
esac
