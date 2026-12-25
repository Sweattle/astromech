"""Sample: a runbook made of single-file C# programs (see `astromech.scripts`).

The same JSON-file "deploy" as `samples.cli.script_python`, with the programs in
samples/cli/script_csharp/scripts, run with ``dotnet run --file``. Needs the .NET 10 SDK.
The first run of each program builds it, which takes a few seconds:

    astromech run --runbook samples.cli.script_csharp:runbook --run-id cs-1 \
        --resource demo --parameter path=script-demo.json --parameter value=on
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage, from_parameter

runbook = Runbook("script-csharp", [
    (Stage("prepare"),
     ScriptStage("scripts/SetKey.cs", shell="dotnet", args=["prepared", "yes"])),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/SetKey.cs", shell="dotnet", args=["setting"],
                 check="scripts/GetKey.cs", want=from_parameter("value", "on"))),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/GetKey.cs", shell="dotnet", args=["setting"])),
])
