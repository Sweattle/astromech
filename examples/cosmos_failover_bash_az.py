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

# The same region normalising `want` as the Python sample ("West US" ->
# "westus"), so all three samples compare regions the same way.
from examples.cosmos_failover_python import target_region

# needs_az=True on every stage: before each script (and its check) runs,
# astromech.azguard checks that az is signed in to a personal account and
# refuses a work one. See "The az account guard" in examples/README.md.
# Same three stages as examples/cosmos_failover_python.py, which explains each
# one in full. Only the scripts (and shell="bash") differ.
runbook = Runbook("cosmos-failover-bash-az", [
    # 1. Read-only checks; a failure here stops the run before the gate.
    (Stage("preflight", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_bash_az/preflight.sh", shell="bash", needs_az=True)),
    # 2. The approval gate and the failover itself. The check script makes it
    #    a no-op when the account already writes in the target region.
    (Stage("failover", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/cosmos_bash_az/failover.sh", shell="bash", needs_az=True,
                 check="scripts/cosmos_bash_az/write_region.sh", want=target_region,
                 timeout=3600)),
    # 3. Read-only confirmation that Azure reports the new write region.
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_bash_az/verify.sh", shell="bash", needs_az=True)),
])
