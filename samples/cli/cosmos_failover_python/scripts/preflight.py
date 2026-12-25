"""Check that the account can fail over to the run's `region`. Read-only.

Exits 1, before anything changes, if the account writes in more than one
region (there is no single write region to move), is not in a Succeeded state,
or has no replica in `region`. Parameters: `group`, `account`, `region`.

Run by the `preflight` stage of samples/cli/cosmos_failover_python/runbook.py. It only
reads the account, so the Runner can always run it again safely.
"""

import json
import os
import shutil
import subprocess
import sys
from typing import Any


def run_parameter(name: str) -> str:
    # Astromech hands each run parameter (--parameter group=...) to the script as an
    # environment variable named ASTROMECH_PARAMETER_<NAME>. A missing parameter is a
    # mistake in how the run was started, so stop with a clear message.
    value = os.environ.get(f"ASTROMECH_PARAMETER_{name.upper()}", "")
    if not value:
        sys.exit(f"set the run parameter {name}=<...>")
    return value


def norm(region: str) -> str:
    # Azure shows region names as "West US"; people often type "westus".
    # Comparing them without spaces and in lower case treats both as the same.
    return region.replace(" ", "").lower()


def show(group: str, account: str) -> Any:
    # `az cosmosdb show` returns the account as JSON, including its regions
    # (failoverPolicies), its current write region (writeLocations) and its
    # health (provisioningState). It reads only; nothing changes.
    az = shutil.which("az") or sys.exit("az is not on PATH")
    done = subprocess.run(
        [az, "cosmosdb", "show", "--resource-group", group, "--name", account,
         "--output", "json"], capture_output=True, text=True)
    # A non-zero exit (not logged in, wrong name, no access) fails the stage,
    # and az's own error text becomes the reason on the audit record.
    if done.returncode:
        sys.exit(done.stderr.strip() or f"az exited {done.returncode}")
    return json.loads(done.stdout)


group, account = run_parameter("group"), run_parameter("account")
target = norm(run_parameter("region"))
found = show(group, account)

# failoverPolicies lists every region the account replicates to, each with a
# priority. Priority 0 is the write region, and the rest are the order Azure
# would promote them in.
policies = sorted(found.get("failoverPolicies") or [], key=lambda p: p["failoverPriority"])
regions = [norm(p["locationName"]) for p in policies]
current = norm(found["writeLocations"][0]["locationName"])
print(f"{account}: writes in {current}; regions by priority: {', '.join(regions)}")

# Collect every reason the failover cannot go ahead, so one run reports them
# all instead of making someone fix them one at a time.
problems: list[str] = []
# A multi-write account already writes in every region, so there is no single
# write region to move and a priority change would not do what was asked.
if found.get("enableMultipleWriteLocations"):
    problems.append("the account writes in several regions; there is no write region to move")
# Do not start a failover while the account is busy with another change
# (for example "Updating"); Azure would refuse it or the result would be muddled.
if found.get("provisioningState") != "Succeeded":
    problems.append(f"the account is {found.get('provisioningState')}, not Succeeded")
# The target must already hold a replica: a failover moves writes to an
# existing region, it does not add one.
if target not in regions:
    problems.append(f"the account has no replica in {target}")
for problem in problems:
    print(f"preflight: {problem}", file=sys.stderr)
# Exit 1 fails the stage, so the run stops before anyone is asked to approve.
if problems:
    sys.exit(1)
# Not a problem: the failover stage's check will see this and skip the work.
if current == target:
    print(f"already writing in {target}: the failover stage will have nothing to do")
else:
    print(f"ready to move writes from {current} to {target}")
