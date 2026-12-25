#!/usr/bin/env bash
# Show the resource group named by the run's `group` parameter. Read-only.
set -euo pipefail
: "${ASTROMECH_PARAMETER_GROUP:?set the run parameter group=<resource group name>}"
az group show --name "$ASTROMECH_PARAMETER_GROUP" --output table
