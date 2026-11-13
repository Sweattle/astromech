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
    # The check script prints the write region as "westus" (no spaces, lower
    # case). The run's input may say "West US", so it is put in the same form
    # here, or the two would never match and the stage would always fail.
    return ctx.inputs.get("region", "").replace(" ", "").lower()


# needs_az=True on every stage: before each script (and its check) runs,
# astromech.azguard checks that az is signed in to a personal account and
# refuses a work one. See "The az account guard" in examples/README.md.
# A runbook is an ordered list of (Stage, handler) pairs. The Runner runs them
# in order, records each one in the ledger and the audit trail, and on a
# re-run skips the stages that already finished.
runbook = Runbook("cosmos-failover-python", [
    # 1. Preflight. READ_ONLY: it changes nothing, so it is always safe to run
    #    again. A non-zero exit here stops the run before the approval gate,
    #    so nobody is asked to approve a failover that cannot work.
    (Stage("preflight", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_python/preflight.py", shell="python", needs_az=True)),
    # 2. Failover, behind the approval gate. gated=True makes the first run
    #    stop here (exit 2) until someone runs `astromech approve --stage
    #    failover`. IRREVERSIBLE because it moves live traffic: if it starts
    #    and never reports back, Astromech will not try it again on its own.
    #    `check` + `want` make it idempotent: before running the failover the
    #    Runner runs write_region.py, and if that already prints the target
    #    region the failover is skipped. After the failover, the same check
    #    must print the target or the stage fails.
    #    timeout=3600: a failover can take a while, so allow up to an hour.
    (Stage("failover", Reversibility.IRREVERSIBLE, gated=True),
     ScriptStage("scripts/cosmos_python/failover.py", shell="python", needs_az=True,
                 check="scripts/cosmos_python/write_region.py", want=target_region,
                 timeout=3600)),
    # 3. Verify. READ_ONLY: an independent look at the account after the
    #    failover, so the run only succeeds if Azure reports the new write
    #    region and a healthy (Succeeded) account.
    (Stage("verify", Reversibility.READ_ONLY),
     ScriptStage("scripts/cosmos_python/verify.py", shell="python", needs_az=True)),
])
