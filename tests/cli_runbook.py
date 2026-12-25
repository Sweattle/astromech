"""A small runbook the command-line tests load by name (tests.cli_runbook:deploy)."""

from __future__ import annotations

from astromech.models import Choice, Parameter, Reversibility, Stage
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
        return ctx.parameters.get(self.key, "done")

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        ACTS[self.key] = ACTS.get(self.key, 0) + 1
        error = ERRORS.get(self.key)
        if error is not None:
            raise error
        STATE[self.key] = ctx.parameters.get(self.key, "done")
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


SEEN: dict[str, str] = {}  # the parameters the last stage to act was given


class Recording(Step):
    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        SEEN.clear()
        SEEN.update(ctx.parameters)
        ACTS[self.key] = ACTS.get(self.key, 0) + 1
        STATE[self.key] = ctx.parameters.get(self.key, "done")
        return None


def _declaring(parameters: list[Parameter], version: str | None = None) -> Runbook:
    return Runbook("deploy", [
        (Stage("prep"), Recording("prep")),
        (Stage("apply", Reversibility.IRREVERSIBLE, gated=True), Recording("apply")),
        (Stage("cleanup"), Recording("cleanup")),
    ], parameters=parameters, version=version)


_REGION = Parameter("region", "Where to deploy.", required=True)
_OWNER = Parameter("owner", "Who owns it.", required=True)
_SIZE = Parameter("size", "How big.", required=True, default="small")
_COLOUR = Parameter("colour", "What colour.", default="")
_NOTE = Parameter("note", "Anything else.")

declared = _declaring([_REGION, _OWNER, _SIZE, _COLOUR, _NOTE])
new_default = _declaring(
    [_REGION, _OWNER, Parameter("size", "How big.", default="large"), _COLOUR, _NOTE], "2")
no_default = _declaring(
    [_REGION, _OWNER, Parameter("size", "How big."), _COLOUR, _NOTE], "3")
adds_required = _declaring(
    [_REGION, _OWNER, _SIZE, _COLOUR, _NOTE,
     Parameter("team", "Which team.", required=True)], "4")
removes_one = _declaring([_REGION, _SIZE, _COLOUR, _NOTE], "5")
renames_one = _declaring(
    [_REGION, Parameter("holder", "Who owns it."), _SIZE, _COLOUR, _NOTE], "6")
adds_defaulted = _declaring(
    [_REGION, _OWNER, _SIZE, _COLOUR, _NOTE,
     Parameter("tier", "Which tier.", required=True, default="basic"),
     Parameter("zone", "Which zone.", default="1")], "7")
declares_none = _declaring([], "8")
choosing = _declaring([Parameter("models", "Which AI.", default="ClaudeCode", choices=(
    Choice("ClaudeCode", "One", "The first."), Choice("Codex", "Two", "The other.")))])


def make_deploy() -> Runbook:
    return deploy


not_a_runbook = 42


def reset() -> None:
    STATE.clear()
    ACTS.clear()
    ERRORS.clear()
    SEEN.clear()
