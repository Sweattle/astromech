#!/usr/bin/env bash
# Set the group's "astromech" tag to the run's `value` input. Other tags stay.
set -euo pipefail
: "${ASTROMECH_INPUT_GROUP:?set the run input group=<resource group name>}"
value="${ASTROMECH_INPUT_VALUE:-on}"
az tag update --operation Merge \
    --resource-id "$(az group show --name "$ASTROMECH_INPUT_GROUP" --query id --output tsv)" \
    --tags "astromech=$value" --output none
echo "tagged $ASTROMECH_INPUT_GROUP: astromech=$value (run $ASTROMECH_RUN_ID)"
