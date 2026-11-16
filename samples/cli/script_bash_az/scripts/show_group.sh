#!/usr/bin/env bash
# Show the resource group named by the run's `group` input. Read-only.
set -euo pipefail
: "${ASTROMECH_INPUT_GROUP:?set the run input group=<resource group name>}"
az group show --name "$ASTROMECH_INPUT_GROUP" --output table
