"""A small runbook the command-line tests load by name (tests.cli_runbook:deploy)."""

from __future__ import annotations

from astromech.models import Reversibility, Stage
from astromech.operations import LongRunningOperation
from astromech.runner import Runbook, StageContext

STATE: dict[str, str] = {}
ACTS: dict[str, int] = {}
ERRORS: dict[str, BaseException] = {}


class Step:
    def __init__(self, key: str) -> None:
        self.key = key

    def observe(self, ctx: StageContext) -> str:
        return STATE.get(self.key, "unset")

    def desired(self, ctx: StageContext) -> str | None:
        return ctx.inputs.get(self.key, "done")

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        ACTS[self.key] = ACTS.get(self.key, 0) + 1
        error = ERRORS.get(self.key)
        if error is not None:
            raise error
        STATE[self.key] = ctx.inputs.get(self.key, "done")
        return None


deploy = Runbook("deploy", [
    (Stage("prep"), Step("prep")),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True), Step("apply")),
    (Stage("cleanup"), Step("cleanup")),
])

# The same runbook as a later version of its code (for the version-pin tests).
deploy_v2 = Runbook("deploy", [
    (Stage("prep"), Step("prep")),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True), Step("apply")),
    (Stage("cleanup"), Step("cleanup")),
], version="2")


def make_deploy() -> Runbook:
    return deploy


not_a_runbook = 42


def reset() -> None:
    STATE.clear()
    ACTS.clear()
    ERRORS.clear()
