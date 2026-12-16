#!/usr/bin/env bash
# publish.sh: build the bundle the deploymentScript downloads, and upload it.
#
# The deploymentScript container starts empty. Its inline bootstrap downloads
# one file, the bundle, from your storage account and runs the run.sh inside
# it. This script makes that bundle from this repo and uploads it:
#
#   bundle.tar.gz
#     run.sh                        the script the container runs
#     requirements.txt              the dependencies, pinned with hashes
#     wheel/astromech_runner-*.whl  the Astromech CLI, built from this repo
#     samples/__init__.py          so `samples.cli.<name>` can be imported
#     samples/cli/__init__.py
#     samples/cli/cosmos_failover_bash_az/...   the runbook and its scripts
#
# Usage, from the repo root, with az signed in to YOUR account (not a work one):
#
#   bash samples/deployment-script/publish.sh \
#       <tenant id> <storage account> <container> [blob name]
#
# The blob name defaults to astromech/bundle.tar.gz, the template's default.
#
# Publish once, before the first run, and again only between runs. A run is
# pinned to the runbook code it began with: if the runbook or its scripts
# change part way through a run, the next rerun stops with exit 5.

set -euo pipefail

# The arguments. ${N:?message} stops with that message if one is missing.
tenant="${1:?usage: publish.sh <tenant id> <storage account> <container> [blob name]}"
account="${2:?usage: publish.sh <tenant id> <storage account> <container> [blob name]}"
container="${3:?usage: publish.sh <tenant id> <storage account> <container> [blob name]}"
blob="${4:-astromech/bundle.tar.gz}"

# The repo root is two folders up from this script (samples/deployment-script).
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"

# Keep the az guard on: refuse to upload unless az is signed in to the tenant
# given above (and never the Microsoft corporate tenant, which the guard always
# refuses). `python -m astromech.azguard` only reads az's local sign-in cache.
export ASTROMECH_AZ_ALLOW_TENANTS="$tenant"
python -m astromech.azguard

# Build the bundle in a scratch folder that is removed however the script ends.
stage_dir="$(mktemp -d)"
trap 'rm -rf "$stage_dir"' EXIT

# The wheel only (--no-deps): the container installs the dependencies itself,
# from the lockfile, each checked against its hash.
python -m pip wheel --quiet --no-deps --wheel-dir "$stage_dir/wheel" "$repo"
cp "$repo/requirements.txt" "$stage_dir/requirements.txt"
# The runbook, with the package files that make it importable. Python caches
# are left out so the bundle is the same on every machine.
mkdir -p "$stage_dir/samples/cli"
cp "$repo/samples/__init__.py" "$stage_dir/samples/"
cp "$repo/samples/cli/__init__.py" "$stage_dir/samples/cli/"
cp -r "$repo/samples/cli/cosmos_failover_bash_az" "$stage_dir/samples/cli/"
find "$stage_dir" -name __pycache__ -type d -prune -exec rm -rf {} +
cp "$here/run.sh" "$stage_dir/run.sh"

# Pack it. -C makes the paths in the archive start at the bundle's root.
tar -czf "$stage_dir/bundle.tar.gz" -C "$stage_dir" run.sh requirements.txt wheel samples

# Upload as you (--auth-mode login: an Azure AD sign-in, no account key). You
# need Storage Blob Data Contributor on the container.
az storage blob upload --auth-mode login --only-show-errors --output none \
    --account-name "$account" --container-name "$container" \
    --name "$blob" --file "$stage_dir/bundle.tar.gz" --overwrite
echo "uploaded the bundle to $account/$container/$blob"
