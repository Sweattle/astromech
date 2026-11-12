"""Check that the account can fail over to the run's `region`. Read-only.

Exits 1, before anything changes, if the account writes in more than one
region (there is no single write region to move), is not in a Succeeded state,
or has no replica in `region`. Inputs: `group`, `account`, `region`.
"""

import json
import os
import shutil
import subprocess
import sys
from typing import Any


def run_input(name: str) -> str:
    value = os.environ.get(f"ASTROMECH_INPUT_{name.upper()}", "")
    if not value:
        sys.exit(f"set the run input {name}=<...>")
    return value


def norm(region: str) -> str:
    return region.replace(" ", "").lower()


def show(group: str, account: str) -> Any:
    az = shutil.which("az") or sys.exit("az is not on PATH")
    done = subprocess.run(
        [az, "cosmosdb", "show", "--resource-group", group, "--name", account,
         "--output", "json"], capture_output=True, text=True)
    if done.returncode:
        sys.exit(done.stderr.strip() or f"az exited {done.returncode}")
    return json.loads(done.stdout)


group, account, target = run_input("group"), run_input("account"), norm(run_input("region"))
found = show(group, account)
policies = sorted(found.get("failoverPolicies") or [], key=lambda p: p["failoverPriority"])
regions = [norm(p["locationName"]) for p in policies]
current = norm(found["writeLocations"][0]["locationName"])
print(f"{account}: writes in {current}; regions by priority: {', '.join(regions)}")

problems: list[str] = []
if found.get("enableMultipleWriteLocations"):
    problems.append("the account writes in several regions; there is no write region to move")
if found.get("provisioningState") != "Succeeded":
    problems.append(f"the account is {found.get('provisioningState')}, not Succeeded")
if target not in regions:
    problems.append(f"the account has no replica in {target}")
for problem in problems:
    print(f"preflight: {problem}", file=sys.stderr)
if problems:
    sys.exit(1)
if current == target:
    print(f"already writing in {target}: the failover stage will have nothing to do")
else:
    print(f"ready to move writes from {current} to {target}")
