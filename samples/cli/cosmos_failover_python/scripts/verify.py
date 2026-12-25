"""Check that the account writes in the run's `region` and is healthy. Read-only.

Exits 1 if not. Parameters: `group`, `account`, `region`.

Run by the `verify` stage of samples/cli/cosmos_failover_python/runbook.py, after the
failover. The failover stage already checked the write region; this stage also
checks that the account settled back into a healthy state, and gives the run a
separate, read-only record of the end result.
"""

import json
import os
import shutil
import subprocess
import sys


def run_parameter(name: str) -> str:
    # Run parameters arrive as ASTROMECH_PARAMETER_<NAME> environment variables.
    value = os.environ.get(f"ASTROMECH_PARAMETER_{name.upper()}", "")
    if not value:
        sys.exit(f"set the run parameter {name}=<...>")
    return value


def norm(region: str) -> str:
    # "West US" and "westus" are the same region.
    return region.replace(" ", "").lower()


group, account = run_parameter("group"), run_parameter("account")
target = norm(run_parameter("region"))
az = shutil.which("az") or sys.exit("az is not on PATH")
# Read-only: a fresh look at the account after the failover.
shown = subprocess.run([az, "cosmosdb", "show", "--resource-group", group, "--name", account,
                        "--output", "json"], capture_output=True, text=True)
if shown.returncode:
    sys.exit(shown.stderr.strip() or f"az exited {shown.returncode}")
found = json.loads(shown.stdout)
current = norm(found["writeLocations"][0]["locationName"])
state = found.get("provisioningState")
# This line goes on the stage's audit record as the evidence of the end state.
print(f"{account}: writes in {current}, {state}")
# sys.exit with a message prints it to stderr and exits 1, failing the stage.
if current != target:
    sys.exit(f"verify: {account} writes in {current}, not {target}")
if state != "Succeeded":
    sys.exit(f"verify: {account} is {state}, not Succeeded")
