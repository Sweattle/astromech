"""The region failover sample only pretends, and asks before the two steps that matter."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from samples.cli.region_failover import runbook
from samples.cli.region_failover.runbook import Pretend


def test_it_asks_before_the_data_and_the_traffic_move() -> None:
    assert [stage.value for stage in runbook.definition.stages if stage.gated] == [
        "fail-over-sql-and-storage", "move-the-traffic"]


def test_each_run_only_notes_its_own_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []
    monkeypatch.setattr("time.sleep", waited.append)
    first, second = (cast(Any, SimpleNamespace(parameters={"folder": str(tmp_path / "new")}, run_id=run)) for run in "12")
    for step in (Pretend("check", 3), Pretend("data", 4)):
        assert step.observe(first) == "not yet"
        assert step.act(first) is None
        assert step.observe(first) == step.desired(first)
        assert step.observe(second) == "not yet"
    assert waited == [3, 4]
    assert json.loads((tmp_path / "new" / "pretend-1.json").read_text(encoding="utf-8")) == {
        "check": "pretended", "data": "pretended"}
