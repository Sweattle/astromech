"""Sample: fail a Cosmos DB account over to another region, in PowerShell 7.

The same failover as `examples.cosmos_failover_python`, with the scripts in
examples/scripts/cosmos_pwsh. Needs `pwsh` and `az` on PATH and `az login`:

    astromech run --runbook examples.cosmos_failover_pwsh:runbook --run-id cf-1 \
        --resource my-account --input group=my-group --input account=my-account \
        --input region=westus

`preflight` and `verify` only read. `failover` is gated and irreversible; its
check reads the write region, so a run that finds it already moved does nothing.
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage

from examples.cosmos_failover_python import target_region

runbook = Runbook("cosmos-failover-pwsh", [
    (Stage("preflight", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_pwsh/Test-Preflight.ps1", shell="pwsh")),
    (Stage("failover", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/cosmos_pwsh/Invoke-Failover.ps1", shell="pwsh",
                 check="scripts/cosmos_pwsh/Get-WriteRegion.ps1", want=target_region,
                 timeout=3600)),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_pwsh/Test-WriteRegion.ps1", shell="pwsh")),
])
