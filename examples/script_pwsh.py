"""Sample: a runbook made of PowerShell 7 scripts (see `astromech.scripts`).

The same JSON-file "deploy" as `examples.script_python`, with the scripts in
examples/scripts/pwsh. Needs `pwsh` on PATH (or ASTROMECH_SHELL_PWSH):

    astromech run --runbook examples.script_pwsh:runbook --run-id ps-1 \
        --resource demo --input path=script-demo.json --input value=on
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage, from_input

runbook = Runbook("script-pwsh", [
    (Stage("prepare"),
     ScriptStage("scripts/pwsh/Set-Key.ps1", shell="pwsh", args=["prepared", "yes"])),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/pwsh/Set-Key.ps1", shell="pwsh", args=["setting"],
                 check="scripts/pwsh/Get-Key.ps1", want=from_input("value", "on"))),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/pwsh/Get-Key.ps1", shell="pwsh", args=["setting"])),
])
