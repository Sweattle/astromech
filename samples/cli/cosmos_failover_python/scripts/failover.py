"""Make the run's `region` the account's write region.

Puts `region` first in the failover priorities and keeps the other regions in
their current order. `az` waits for the failover to finish.
Parameters: `group`, `account`, `region`.

Run by the `failover` stage of samples/cli/cosmos_failover_python/runbook.py, only after
the run has been approved. Before it runs, the Runner runs write_region.py; if
the account already writes in `region`, this script is not run at all.

This is a planned failover (a priority change): Azure moves writes over
cleanly while both regions are up. If the write region is down, Azure advises
a forced failover instead, which this sample does not do.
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
where = ["--resource-group", group, "--name", account]

# Read the account's regions now, not from the preflight, because time has
# passed while the run waited for approval and the regions may have changed.
# flush=True puts each progress line in the pipeline log at once.
print(f"reading the regions of {account}", flush=True)
shown =subprocess.run([az, "cosmosdb", "show", *where, "--output", "json"],
                       capture_output=True, text=True)
if shown.returncode:
    sys.exit(shown.stderr.strip() or f"az exited {shown.returncode}")
policies = sorted(json.loads(shown.stdout)["failoverPolicies"],
                  key=lambda p: p["failoverPriority"])
# Keep the names exactly as Azure spells them ("West US") for the az call.
names = [p["locationName"] for p in policies]
first = [n for n in names if norm(n) == target]
if not first:
    sys.exit(f"the account has no replica in {target}")
# The new order: the target region first (priority 0, the write region), then
# every other region in the order it had before. Azure needs every region in
# the list, so none may be dropped.
order = first + [n for n in names if norm(n) != target]

print(f"failing {account} over to {first[0]}: {', '.join(order)}", flush=True)
# `az cosmosdb failover-priority-change` takes "Region=priority" pairs. Giving
# the target priority 0 makes it the write region. az waits for Azure to
# finish, so when it returns 0 the failover is done. That can take many
# minutes with nothing printed, so say so; Astromech adds a "still running"
# line to the log every 30 seconds while az is quiet.
print("waiting for Azure to finish the failover (this can take a while)", flush=True)
moved =subprocess.run([az, "cosmosdb", "failover-priority-change", *where,
                        "--failover-policies", *[f"{n}={i}" for i, n in enumerate(order)],
                        "--output", "none"])
# Pass az's exit code on, so a failed failover fails the stage with that code.
if moved.returncode:
    sys.exit(moved.returncode)
# The Runner now runs write_region.py again; it must print the target region,
# or the stage fails even though az exited 0.
print(f"{account} now writes in {first[0]} (run {os.environ.get('ASTROMECH_RUN_ID')})")
