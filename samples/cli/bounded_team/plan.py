"""The Plan runbook: agree what the job is before anyone starts it.

    astromech run --store sqlite --runbook samples.cli.bounded_team.plan:runbook \\
        --run-id plan-1 --resource <the project> \\
        --parameter job=<a text file describing the job> \\
        --parameter repo=<the repo's full address> --parameter branch=<the branch to work from> \\
        --parameter work=<the agents' copy> --parameter state=<the state folder>

It gets the latest code, has the Planner write the contract, then stops for you to
read it: <run id>.contract.md in the state folder. The repo and the branch go in
the contract, so Build and Release never ask for them. In a runbook set, keep them in a
variable group. `--models` with `Codex`, `Grok`, `Gemini`, `Copilot`, `Qwen` or `DeepSeek` has
that AI do the work instead of Claude Code. `--parameter crew=coder=<model>:<effort>` changes what a
role uses. `--models Splice` lets each role have its own AI, as in
`--parameter crew=coder=Codex/<model>:<effort>`. All of that goes in the contract, so all
three runbooks use the same AIs and models.

Approve it, run the same command again, and the contract is locked:

    astromech approve --store sqlite --runbook samples.cli.bounded_team.plan:runbook \\
        --run-id plan-1 --stage lock-contract --by "<your name>"
"""

from __future__ import annotations

from astromech.models import Parameter, Stage
from astromech.runner import Runbook

from .contract import WriteContract
from .lens_temper import LensTemper
from .lock import LockContract
from .roles import CREW, MODELS
from .setupcheck import STATE, WORK, CheckSetup

runbook = Runbook("bounded-team-plan", [
    (Stage("check-setup"), CheckSetup()),
    (Stage("write-contract"), WriteContract()),
    (Stage("lens-temper"), LensTemper()),
    (Stage("lock-contract", gated=True), LockContract()),
], parameters=[
    Parameter("job", "A text file that says what you want done, in your own words",
              required=True),
    Parameter("repo", "The full address of the project's repo, as you would clone it",
              required=True),
    Parameter("branch", "The branch to work from, which the pull request goes into",
              required=True),
    MODELS, CREW, WORK, STATE,
    Parameter("lens-temper", "Optional Lens Temper folder for advisory contract reviews"),
])
