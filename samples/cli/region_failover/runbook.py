"""A pretend region failover, to see a longer runbook on the panel.

    astromech ui --runbook samples.cli.region_failover:runbook --resource pretend-region

It never touches Azure. Each stage waits a few seconds, then notes in a local file that it
was done. The run stops for approval twice: before SQL and storage fail over, and before the
traffic moves.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from astromech.models import Parameter, Reversibility, Stage
from astromech.operations import LongRunningOperation
from astromech.runner import Runbook, StageContext

FOLDER = ".astromech/region-failover"


class Pretend:
    """Waits, then notes in the run's file that the step was done."""

    def __init__(self, step: str, seconds: float) -> None:
        self.step = step
        self.seconds = seconds

    def _file(self, ctx: StageContext) -> Path:
        # Each run has its own file, so it starts from nothing.
        return Path(ctx.parameters.get("folder", FOLDER)) / f"pretend-{ctx.run_id}.json"

    def _done(self, ctx: StageContext) -> dict[str, str]:
        file = self._file(ctx)
        if not file.exists():
            return {}
        return {str(k): str(v) for k, v in json.loads(file.read_text(encoding="utf-8")).items()}

    def observe(self, ctx: StageContext) -> str:
        return self._done(ctx).get(self.step, "not yet")

    def desired(self, ctx: StageContext) -> str | None:
        return "pretended"

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        time.sleep(self.seconds)
        file = self._file(ctx)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({**self._done(ctx), self.step: "pretended"}, indent=2), encoding="utf-8")
        return None


runbook = Runbook("region-failover", [
    (Stage("check", Reversibility.READ_ONLY), Pretend("check", 3)),
    (Stage("fail-over-sql-and-storage", Reversibility.IRREVERSIBLE, gated=True), Pretend("data", 4)),
    (Stage("start-servers-and-network"), Pretend("servers", 4)),
    (Stage("start-the-apps"), Pretend("apps", 3)),
    (Stage("move-the-traffic", gated=True), Pretend("traffic", 3)),
], parameters=[
    Parameter("folder", "Where to note what was pretended.", default=FOLDER),
])
