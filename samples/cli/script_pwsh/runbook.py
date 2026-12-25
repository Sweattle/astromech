"""Sample: a runbook made of PowerShell 7 scripts (see `astromech.scripts`).

The same JSON-file "deploy" as `samples.cli.script_python`, with the scripts in
samples/cli/script_pwsh/scripts. Needs `pwsh` on PATH (or ASTROMECH_SHELL_PWSH):

    astromech run --runbook samples.cli.script_pwsh:runbook --run-id ps-1 \
        --resource demo --parameter path=script-demo.json --parameter value=on
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage, from_parameter

runbook = Runbook("script-pwsh", [
    (Stage("prepare"),
     ScriptStage("scripts/Set-Key.ps1", shell="pwsh", args=["prepared", "yes"])),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/Set-Key.ps1", shell="pwsh", args=["setting"],
                 check="scripts/Get-Key.ps1", want=from_parameter("value", "on"))),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/Get-Key.ps1", shell="pwsh", args=["setting"])),
])
