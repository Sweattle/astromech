#!/usr/bin/env bash
# Set the group's "astromech" tag to the run's `value` parameter. Other tags stay.
set -euo pipefail
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
value="${ASTROMECH_PARAMETER_VALUE:-on}"
az tag update --operation Merge \
    --resource-id "$(az group show --name "$ASTROMECH_PARAMETER_GROUP" --query id --output tsv)" \
    --tags "astromech=$value" --output none
echo "tagged $ASTROMECH_PARAMETER_GROUP: astromech=$value (run $ASTROMECH_RUN_ID)"
