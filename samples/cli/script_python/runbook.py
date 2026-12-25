"""Sample: a runbook made of Python scripts (see `astromech.scripts`).

It "deploys" a setting into a JSON file, like `samples.cli.hello`, but each stage
is a script in samples/cli/script_python/scripts instead of a Python class:

    astromech run --runbook samples.cli.script_python:runbook --run-id py-1 \
        --resource demo --parameter path=script-demo.json --parameter value=on

`apply` is irreversible and gated: the first run stops there (exit 2) until
`astromech approve --stage apply` records an approval. Its check script reads
the file back, so a re-run that finds the value already set does nothing.
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage, from_parameter

runbook = Runbook("script-python", [
    (Stage("prepare"),
     ScriptStage("scripts/set_key.py", shell="python", args=["prepared", "yes"])),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/set_key.py", shell="python", args=["setting"],
                 check="scripts/get_key.py", want=from_parameter("value", "on"))),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/get_key.py", shell="python", args=["setting"])),
])
