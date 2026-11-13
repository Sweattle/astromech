"""Sample: a runbook of Bash scripts that use the Azure CLI (see `astromech.scripts`).

It sets an ``astromech`` tag on a resource group you name. Needs `bash` and
`az` on PATH, and `az login` (in a pipeline, an AzureCLI task or a federated
login does that). The resource group must already exist:

    astromech run --runbook examples.script_bash_az:runbook --run-id az-1 \
        --resource my-group --input group=my-group --input value=on

`show` only reads. `tag` is gated, so the first run stops there (exit 2) until
`astromech approve --stage tag` records an approval. A tag can be put back, so
`tag` is declared reversible: if a run dies part way, the next run simply tries
again. Its check reads the tag, so a re-run that finds it set does nothing.
"""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.scripts import ScriptStage, from_input


# needs_az=True on every stage: before each script (and its check) runs,
# astromech.azguard checks that az is signed in to a personal account and
# refuses a work one. See "The az account guard" in examples/README.md.
runbook = Runbook("script-bash-az", [
    (Stage("show", Reversibility.READ_ONLY),
     ScriptStage("scripts/bash_az/show_group.sh", shell="bash", needs_az=True)),
    (Stage("tag", Reversibility.REVERSIBLE, gated=True),
     ScriptStage("scripts/bash_az/set_tag.sh", shell="bash", needs_az=True,
                 check="scripts/bash_az/get_tag.sh", want=from_input("value", "on"),
                 timeout=600)),
])
