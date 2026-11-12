"""Sample: fail a Cosmos DB account over to another region, in Bash and az.

The same failover as `examples.cosmos_failover_python`, with the scripts in
examples/scripts/cosmos_bash_az. Needs `bash` and `az` on PATH and `az login`
(in a pipeline, an AzureCLI task or a federated login does that):

    astromech run --runbook examples.cosmos_failover_bash_az:runbook --run-id cf-1 \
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

runbook = Runbook("cosmos-failover-bash-az", [
    (Stage("preflight", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_bash_az/preflight.sh", shell="bash")),
    (Stage("failover", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/cosmos_bash_az/failover.sh", shell="bash",
                 check="scripts/cosmos_bash_az/write_region.sh", want=target_region,
                 timeout=3600)),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_bash_az/verify.sh", shell="bash")),
])
