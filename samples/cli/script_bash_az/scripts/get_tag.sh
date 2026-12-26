#!/usr/bin/env bash
# Print the group's "astromech" tag, or "unset". Used as a stage's check.
set -euo pipefail
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
value=$(az group show --name "$ASTROMECH_PARAMETER_GROUP" --query "tags.astromech" --output tsv)
echo "${value:-unset}"
