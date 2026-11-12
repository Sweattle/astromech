"""Sample: fail a Cosmos DB account over to another region, in Python scripts.

Moves the write region of a single-write-region Azure Cosmos DB account to
another region it already replicates to, with the Azure CLI. The scripts are
in examples/scripts/cosmos_python. Needs `az` on PATH and `az login`:

    astromech run --runbook examples.cosmos_failover_python:runbook --run-id cf-1 \
        --resource my-account --input group=my-group --input account=my-account \
        --input region=westus

This is a planned failover (a failover priority change), for a drill or a
move. Azure advises a forced failover instead while the write region itself is
down; that is not covered here.

`region` is the region to write in after the failover. "West US" and "westus"
both work: the scripts compare region names without spaces or case.

Stages:

* `preflight` only reads. It fails the run before anything changes if the
  account is not healthy, writes in more than one region, or has no replica
  in `region`.
* `failover` is gated: the first run stops there (exit 2) until
  `astromech approve --stage failover` records an approval. It is declared
  irreversible, since a failover moves live traffic: if a run dies part way,
  it is not tried again and the run needs a look (exit 3). Its check reads the
  write region, so a run that finds the account already writing in `region`
  does nothing.
* `verify` only reads. It fails unless the account writes in `region` and is
  in a Succeeded state.
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook, StageContext
from astromech.scripts import ScriptStage


def target_region(ctx: StageContext) -> str:
    """The run's `region` input, as the check script prints region names."""
    return ctx.inputs.get("region", "").replace(" ", "").lower()


runbook = Runbook("cosmos-failover-python", [
    (Stage("preflight", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_python/preflight.py", shell="python")),
    (Stage("failover", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/cosmos_python/failover.py", shell="python",
                 check="scripts/cosmos_python/write_region.py", want=target_region,
                 timeout=3600)),
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_python/verify.py", shell="python")),
])
