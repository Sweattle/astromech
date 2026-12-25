"""Print KEY from the demo JSON file, or "unset". Used as a stage's check."""

import json
import os
import sys
from pathlib import Path

key = sys.argv[1]
path = Path(os.environ.get("ASTROMECH_PARAMETER_PATH", "script-demo.json"))
data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
print(data.get(key, "unset"))
