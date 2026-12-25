"""Say whether the account is in the middle of a change: prints busy or idle.

Used as the failover stage's busy check. Parameters: `group`, `account`.

Why it exists: `az cosmosdb failover-priority-change` can run for a long
time. If the worker dies while az is waiting, the next run finds the failover
stage "started, never finished" and must not simply run it again. It runs
this script instead. "busy" means Azure is still working on the account, so
the run waits and looks again. "idle" means nothing is in flight, and the
stage's check (write_region.py) then says whether the failover landed.

This only reads. The last line it prints must be exactly `busy` or `idle`.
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
# Read-only: ask Azure for the account.
shown = subprocess.run([az, "cosmosdb", "show", "--resource-group", group, "--name", account,
                        "--output", "json"], capture_output=True, text=True)
if shown.returncode:
    sys.exit(shown.stderr.strip() or f"az exited {shown.returncode}")
state = json.loads(shown.stdout)["provisioningState"]
# Show the state in the log, then give the answer on the last line.
print(f"the account is {state}")
# Succeeded, Failed and Canceled all mean Azure has stopped working on the
# account. Anything else (Updating, ...) is a change still in flight.
print("idle" if state in ("Succeeded", "Failed", "Canceled") else "busy")
