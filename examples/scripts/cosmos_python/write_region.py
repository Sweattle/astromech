"""Print the account's write region, without spaces, in lower case (westus).

Used as the failover stage's check. Inputs: `group`, `account`.
"""

import json
import os
import shutil
import subprocess
import sys

group = os.environ.get("ASTROMECH_INPUT_GROUP") or sys.exit("set the run input group=<...>")
account = os.environ.get("ASTROMECH_INPUT_ACCOUNT") or sys.exit("set the run input account=<...>")
az = shutil.which("az") or sys.exit("az is not on PATH")
shown = subprocess.run([az, "cosmosdb", "show", "--resource-group", group, "--name", account,
                        "--output", "json"], capture_output=True, text=True)
if shown.returncode:
    sys.exit(shown.stderr.strip() or f"az exited {shown.returncode}")
print(json.loads(shown.stdout)["writeLocations"][0]["locationName"].replace(" ", "").lower())
