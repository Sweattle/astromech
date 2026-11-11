"""Sample: a runbook made of Python scripts (see `astromech.scripts`).

It "deploys" a setting into a JSON file, like `examples.hello`, but each stage
is a script in examples/scripts/python instead of a Python class:

    astromech run --runbook examples.script_python:runbook --run-id py-1 \
        --resource demo --input path=script-demo.json --input value=on

`apply` is irreversible and gated: the first run stops there (exit 2) until
`astromech approve --stage apply` records an approval. Its check script reads
the file back, so a re-run that finds the value already set does nothing.
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage, from_input

runbook = Runbook("script-python", [
    (Stage("prepare"),
     ScriptStage("scripts/python/set_key.py", shell="python", args=["prepared", "yes"])),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/python/set_key.py", shell="python", args=["setting"],
                 check="scripts/python/get_key.py", want=from_input("value", "on"))),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/python/get_key.py", shell="python", args=["setting"])),
])
