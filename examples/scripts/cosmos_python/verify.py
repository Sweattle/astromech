"""Check that the account writes in the run's `region` and is healthy. Read-only.

Exits 1 if not. Inputs: `group`, `account`, `region`.
"""

import json
import os
import shutil
import subprocess
import sys


def run_input(name: str) -> str:
    value = os.environ.get(f"ASTROMECH_INPUT_{name.upper()}", "")
    if not value:
        sys.exit(f"set the run input {name}=<...>")
    return value


def norm(region: str) -> str:
    return region.replace(" ", "").lower()


group, account, target = run_input("group"), run_input("account"), norm(run_input("region"))
az = shutil.which("az") or sys.exit("az is not on PATH")
shown = subprocess.run([az, "cosmosdb", "show", "--resource-group", group, "--name", account,
                        "--output", "json"], capture_output=True, text=True)
if shown.returncode:
    sys.exit(shown.stderr.strip() or f"az exited {shown.returncode}")
found = json.loads(shown.stdout)
current = norm(found["writeLocations"][0]["locationName"])
state = found.get("provisioningState")
print(f"{account}: writes in {current}, {state}")
if current != target:
    sys.exit(f"verify: {account} writes in {current}, not {target}")
if state != "Succeeded":
    sys.exit(f"verify: {account} is {state}, not Succeeded")
