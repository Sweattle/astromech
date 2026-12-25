"""A tiny example runbook: it "deploys" a setting into a JSON file.

It is declared the one way Astromech supports: a `Runbook` of
``(Stage, handler)`` pairs, where each handler has `observe`, `desired` and `act`.

The file stands in for a real system so the example runs anywhere:

    astromech plan --runbook samples.cli.hello:runbook
    astromech run  --runbook samples.cli.hello:runbook --run-id demo-1 \\
        --resource demo --parameter path=hello-world.json --parameter value=on

`apply` is irreversible and gated, so the first run stops there (exit 2) until
`astromech approve --stage apply` records an approval.

Both parameters are optional: leave them off and the defaults above are used.
"""

from __future__ import annotations

import json
from pathlib import Path

from astromech.models import Parameter, Reversibility, Stage
from astromech.operations import LongRunningOperation
from astromech.runner import Runbook, StageContext


def _load(ctx: StageContext) -> dict[str, str]:
    path = Path(ctx.parameters.get("path", "hello-world.json"))
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()}


def _save(ctx: StageContext, data: dict[str, str]) -> None:
    path = Path(ctx.parameters.get("path", "hello-world.json"))
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


class SetKey:
    """Sets one key in the file to a value."""

    def __init__(self, key: str, value_parameter: str | None = None, value: str = "yes") -> None:
        self.key = key
        self.value_parameter = value_parameter
        self.value = value

    def _want(self, ctx: StageContext) -> str:
        if self.value_parameter is None:
            return self.value
        return ctx.parameters.get(self.value_parameter, self.value)

    def observe(self, ctx: StageContext) -> str:
        return _load(ctx).get(self.key, "unset")

    def desired(self, ctx: StageContext) -> str | None:
        return self._want(ctx)

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        data = _load(ctx)
        data[self.key] = self._want(ctx)
        _save(ctx, data)
        return None


runbook = Runbook("hello", [
    (Stage("prepare"), SetKey("prepared")),
    (Stage("apply", Reversibility.IRREVERSIBLE, gated=True), SetKey("setting", "value", "on")),
    (Stage("verify"), SetKey("verified")),
], parameters=[
    Parameter("path", "The JSON file to write the setting into.", default="hello-world.json"),
    Parameter("value", "The value to give the setting.", default="on"),
])
