"""Set KEY in the demo JSON file to VALUE (or to the run's `value` parameter).

    python set_key.py KEY [VALUE]

The file is the run's `path` parameter (default script-demo.json).
"""

import json
import os
import sys
from pathlib import Path

key = sys.argv[1]
value = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("ASTROMECH_PARAMETER_VALUE", "on")
path = Path(os.environ.get("ASTROMECH_PARAMETER_PATH", "script-demo.json"))

data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
data[key] = value
path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
print(f"{path}: {key} = {value} (run {os.environ['ASTROMECH_RUN_ID']})")
