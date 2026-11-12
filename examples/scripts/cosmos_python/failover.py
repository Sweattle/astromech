"""Make the run's `region` the account's write region.

Puts `region` first in the failover priorities and keeps the other regions in
their current order. `az` waits for the failover to finish.
Inputs: `group`, `account`, `region`.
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
where = ["--resource-group", group, "--name", account]

shown = subprocess.run([az, "cosmosdb", "show", *where, "--output", "json"],
                       capture_output=True, text=True)
if shown.returncode:
    sys.exit(shown.stderr.strip() or f"az exited {shown.returncode}")
policies = sorted(json.loads(shown.stdout)["failoverPolicies"],
                  key=lambda p: p["failoverPriority"])
names = [p["locationName"] for p in policies]
first = [n for n in names if norm(n) == target]
if not first:
    sys.exit(f"the account has no replica in {target}")
order = first + [n for n in names if norm(n) != target]

print(f"failing {account} over to {first[0]}: {', '.join(order)}", flush=True)
moved = subprocess.run([az, "cosmosdb", "failover-priority-change", *where,
                        "--failover-policies", *[f"{n}={i}" for i, n in enumerate(order)],
                        "--output", "none"])
if moved.returncode:
    sys.exit(moved.returncode)
print(f"{account} now writes in {first[0]} (run {os.environ.get('ASTROMECH_RUN_ID')})")
