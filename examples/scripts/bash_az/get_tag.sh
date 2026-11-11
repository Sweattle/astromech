#!/usr/bin/env bash
# Print the group's "astromech" tag, or "unset". Used as a stage's check.
set -euo pipefail
: "${ASTROMECH_INPUT_GROUP:?set the run input group=<resource group name>}"
value=$(az group show --name "$ASTROMECH_INPUT_GROUP" --query "tags.astromech" --output tsv)
echo "${value:-unset}"
