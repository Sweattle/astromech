"""Sample: fail a Cosmos DB account over to another region, in Bash and az.

The same failover as `samples.cli.cosmos_failover_python`, with the scripts in
samples/cli/cosmos_failover_bash_az/scripts. Needs `bash` and `az` on PATH and `az login`
(in a pipeline, an AzureCLI task or a federated login does that):

    astromech run --runbook samples.cli.cosmos_failover_bash_az:runbook --run-id cf-1 \
        --resource my-account --parameter group=my-group --parameter account=my-account \
        --parameter region=westus

`preflight` and `verify` only read. `failover` is gated and irreversible; its
check reads the write region, so a run that finds it already moved does nothing.
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook, StageContext
from astromech.scripts import ScriptStage


def target_region(ctx: StageContext) -> str:
    """The run's `region` parameter, as the check script prints region names."""
    # The check script prints the write region as "westus" (no spaces, lower
    # case). The run's parameter may say "West US", so it is put in the same form
    # here, or the two would never match and the stage would always fail.
    # (Each Cosmos sample has its own copy, so every sample folder stands
    # alone and is pinned as one unit.)
    return ctx.parameters.get("region", "").replace(" ", "").lower()


# needs_az=True on every stage: before each script (and its check) runs,
# astromech.azguard checks that az is signed in to a personal account and
# refuses a work one. See "The az account guard" in samples/cli/README.md.
# Same three stages as samples/cli/cosmos_failover_python/runbook.py, which explains each
# one in full. Only the scripts (and shell="bash") differ.
runbook = Runbook("cosmos-failover-bash-az", [
    # 1. Read-only checks; a failure here stops the run before the gate.
    (Stage("preflight", Reversibility.READ_ONLY),
     ScriptStage("scripts/preflight.sh", shell="bash", needs_az=True)),
    # 2. The approval gate and the failover itself. The check script makes it
    #    a no-op when the account already writes in the target region. The
    #    busy check is for a run that died part way: the next run waits while
    #    it prints "busy" (the account is mid-change) and never fails over twice.
    (Stage("failover", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/failover.sh", shell="bash", needs_az=True,
                 check="scripts/write_region.sh", want=target_region,
                 busy_check="scripts/busy.sh",
                 timeout=3600)),
    # 3. Read-only confirmation that Azure reports the new write region.
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/verify.sh", shell="bash", needs_az=True)),
])
