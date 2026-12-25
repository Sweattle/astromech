"""Print the account's write region, without spaces, in lower case (westus).

Used as the failover stage's check. Parameters: `group`, `account`.

How a check works: the Runner runs this before the failover script and
compares the last line it prints with the stage's `want` (the run's `region`
parameter, also written as "westus"). If they already match, the failover is
skipped, so running the runbook twice never fails over twice. After the
failover script exits 0, the Runner runs this again, and the stage only passes
if it now prints the target region.
"""

import json
import os
import shutil
import subprocess
import sys

group = os.environ.get("ASTROMECH_PARAMETER_GROUP") or sys.exit("set the run parameter group=<...>")
account = (os.environ.get("ASTROMECH_PARAMETER_ACCOUNT")
           or sys.exit("set the run parameter account=<...>"))
az = shutil.which("az") or sys.exit("az is not on PATH")
# Read-only: ask Azure for the account and take its current write region.
shown = subprocess.run([az, "cosmosdb", "show", "--resource-group", group, "--name", account,
                        "--output", "json"], capture_output=True, text=True)
if shown.returncode:
    sys.exit(shown.stderr.strip() or f"az exited {shown.returncode}")
# writeLocations[0] is the region that takes writes. Print it in the same
# "westus" form as `want`, so the Runner can compare the two as plain text.
print(json.loads(shown.stdout)["writeLocations"][0]["locationName"].replace(" ", "").lower())
