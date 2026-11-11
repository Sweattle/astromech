"""Sample: a runbook made of single-file C# programs (see `astromech.scripts`).

The same JSON-file "deploy" as `examples.script_python`, with the programs in
examples/scripts/csharp, run with ``dotnet run --file``. Needs the .NET 10 SDK.
The first run of each program builds it, which takes a few seconds:

    astromech run --runbook examples.script_csharp:runbook --run-id cs-1 \
        --resource demo --input path=script-demo.json --input value=on
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage, from_input

runbook = Runbook("script-csharp", [
    (Stage("prepare"),
     ScriptStage("scripts/csharp/SetKey.cs", shell="dotnet", args=["prepared", "yes"])),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/csharp/SetKey.cs", shell="dotnet", args=["setting"],
                 check="scripts/csharp/GetKey.cs", want=from_input("value", "on"))),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/csharp/GetKey.cs", shell="dotnet", args=["setting"])),
])
