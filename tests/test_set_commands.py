"""Runbook sets from the command line."""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

import astromech
from astromech.cli import EXIT_USAGE, Services, main
from astromech.panel import Board
from tests.test_cli import Env

RUNBOOKS = '''
from pathlib import Path
from astromech.models import Parameter, Stage
from astromech.runner import Runbook, StageOutput

class Step:
    def observe(self, ctx): return "yes" if Path(ctx.run_id + ctx.stage.value).exists() else "no"
    def desired(self, ctx): return "yes"
    def act(self, ctx):
        Path(ctx.run_id + ctx.stage.value).write_text("done", encoding="utf-8")
        ctx.record_output(StageOutput(digests=("print-of-" + ctx.run_id,)))

PARAMETERS = [Parameter("account", "Which.", required=True), Parameter("from_run", "A run."),
              Parameter("print", "A print."), Parameter("region", "Where."),
              Parameter("note", "A note.", default="none")]
plan = Runbook("plan", [(Stage("look"), Step())], parameters=PARAMETERS)
apply = Runbook("apply", [(Stage("swap", gated=True), Step())], parameters=PARAMETERS)
'''


class SetEnv(Env):
    """The in-memory stores, with an audit trail that can be read back."""

    def factory(self, args: argparse.Namespace, environ: Mapping[str, str]) -> Services:
        return dataclasses.replace(super().factory(args, environ), audit_reader=self.sink)


@pytest.fixture(autouse=True)
def runbooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    module = f"set_cli_{tmp_path.name}"
    (tmp_path / f"{module}.py").write_text(RUNBOOKS, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(astromech.__file__).parents[1]))
    return module


def _write(folder: Path, module: str, region: bool = False) -> str:
    extra = {"region": "$(Region)"} if region else {}
    books: list[dict[str, Any]] = [
        {"name": "Plan", "runbook": f"{module}:plan", "resource": "$(Account)",
         "parameters": {"account": "$(Account)"}},
        {"name": "Apply", "runbook": f"{module}:apply", "resource": "$(Account)",
         "parameters": {"account": "$(Account)", "from_run": "$(Plan.run)",
                        "print": "$(Plan.fingerprint)", **extra}},
    ]
    folder.mkdir(exist_ok=True)
    path = folder / "failover.json"
    path.write_text(json.dumps({
        "environments": {"Test": {"Account": "test-db"}, "Prod": {"Account": "prod-db"}},
        "runbooks": books}), encoding="utf-8")
    return str(path)


def _parameters(env: Env, runbook: str, run_id: str) -> dict[str, str]:
    run = env.runs.get(runbook, run_id)
    assert run is not None
    return dict(run.parameters)


def test_a_set_stops_at_an_approval_and_carries_on(tmp_path: Path, runbooks: str) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks)
    go = ("run", "--set", path, "--run-id", "42", "--environment", "Test")

    code, text = env.cli(*go)
    assert code == 2 and "approve" in text and "--name=Apply" in text and "--run-id=42" in text
    assert _parameters(env, "apply", "42-Apply") == {
        "account": "test-db", "from_run": "42-Plan", "print": "print-of-42-Plan",
        "note": "none"}

    code, text = env.cli("approve", "--set", path, "--name", "Apply", "--run-id", "42",
                         "--stage", "swap", "--by", "ann")
    assert code == 0, text
    code, text = env.cli(*go, "--json")
    result = json.loads(text)
    assert code == 0
    assert (result["run_id"], result["runbook"], result["runbook_run_id"]) == (
        "42", "Apply", "42-Apply")

    before = len(env.sink.records)
    code, text = env.cli(*go)
    assert code == 0 and "42-Plan is done" in text and len(env.sink.records) == before


def test_a_failed_stage_of_a_set_says_how_to_reopen_it(tmp_path: Path, runbooks: str) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks)
    module = tmp_path / f"{runbooks}.py"
    module.write_text(RUNBOOKS.replace(
        'write_text("done", encoding="utf-8")', "exists()"), encoding="utf-8")
    code, text = env.cli("run", "--set", path, "--run-id", "42", "--environment", "Test")
    assert code == 1, text
    for text in (text, env.cli("status", "--set", path, "--run-id", "42")[1]):
        [hint] = [line for line in text.splitlines() if "astromech reopen" in line]
        assert "--name=Plan --run-id=42 --stage look" in hint and "--set=" in hint


def test_a_missing_value_starts_nothing(tmp_path: Path, runbooks: str) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks, region=True)
    code, text = env.cli("run", "--set", path, "--run-id", "1", "--environment", "Test")
    assert code == EXIT_USAGE
    assert "Nothing sets Region. Put it in a variable group, or give --parameter region" in text
    assert env.runs.get("plan", "1-Plan") is not None
    assert env.runs.get("apply", "1-Apply") is None


def test_doing_what_a_missing_value_says_carries_the_trip_on(
    tmp_path: Path, runbooks: str,
) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks, region=True)
    go = ("run", "--set", path, "--environment", "Test")
    assert env.cli(*go, "--run-id", "1")[0] == EXIT_USAGE  # Plan is done, Apply needs a value
    code, text = env.cli(*go, "--run-id", "1", "--parameter", "region=west")
    assert code == 2, text
    assert _parameters(env, "apply", "1-Apply")["region"] == "west"
    assert "region" not in _parameters(env, "plan", "1-Plan")  # it kept what it began with
    code, text = env.cli(*go, "--run-id", "1", "--parameter", "region=east")
    assert code == EXIT_USAGE and "1-Apply cannot carry on: region" in text
    assert env.cli("approve", "--set", path, "--name", "Apply", "--run-id", "1",
                   "--stage", "swap", "--by", "ann")[0] == 0
    for _ in range(2):  # the same command carries on, and is harmless once all is done
        code, text = env.cli(*go, "--run-id", "1", "--parameter", "region=west")
        assert code == 0, text

    code, text = env.cli(*go, "--run-id", "2")
    assert "add --name Apply" in text
    code, text = env.cli(*go, "--run-id", "2", "--name", "Apply", "--parameter", "region=west")
    assert code == 2, text


def test_a_missing_resource_can_be_given_after_a_runbook_has_finished(
    tmp_path: Path, runbooks: str,
) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks)
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    raw["runbooks"][1]["resource"] = ""
    Path(path).write_text(json.dumps(raw), encoding="utf-8")
    go = ("run", "--set", path, "--run-id", "1", "--environment", "Test")
    code, text = env.cli(*go)
    assert code == EXIT_USAGE and "--resource" in text
    code, text = env.cli(*go, "--resource", "elsewhere")
    assert code == 2, text
    applied, planned = env.runs.get("apply", "1-Apply"), env.runs.get("plan", "1-Plan")
    assert applied is not None and applied.resource_id == "elsewhere"
    assert planned is not None and planned.resource_id == "test-db"


def test_environments(tmp_path: Path, runbooks: str) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks)
    go = ("run", "--set", path, "--run-id", "1")
    for extra in ((), ("--environment", "Dev")):
        code, text = env.cli(*go, *extra)
        assert code == EXIT_USAGE and "Test, Prod" in text
    assert env.cli(*go, "--environment", "Test")[0] == 2
    code, text = env.cli(*go, "--environment", "Prod")
    assert code == EXIT_USAGE and "began in Test" in text
    assert env.cli(*go)[0] == 2  # the trip's own is used


def test_a_refused_run_says_where_the_trip_is(tmp_path: Path, runbooks: str) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks)
    go = ("run", "--set", path, "--run-id", "42", "--json")
    assert env.cli(*go, "--environment", "Test")[0] == 2
    for extra in (("--environment", "Prod"), ("--parameter", "nope=1"),
                  ("--parameter", "broken"), ("--parameter", "account=other"),
                  ("--resource", "other"), ("--group", "Nope")):
        code, text = env.cli(*go, *extra)
        result = json.loads(text)
        assert code == EXIT_USAGE, text
        assert (result["runbook"], result["runbook_run_id"]) == ("Apply", "42-Apply"), text


def test_the_printed_approval_keeps_the_mutable_audit_flag(
    tmp_path: Path, runbooks: str,
) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks)
    code, text = env.cli("run", "--set", path, "--run-id", "1", "--environment", "Test",
                         "--audit-allow-mutable")
    assert code == 2 and "--audit-allow-mutable" in text, text


def test_two_trips_do_not_mix(tmp_path: Path, runbooks: str) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks)
    assert env.cli("run", "--set", path, "--run-id", "1", "--environment", "Test")[0] == 2
    code, text = env.cli("run", "--set", path, "--run-id", "2", "--name", "Apply",
                         "--environment", "Test")
    assert code == EXIT_USAGE and "Finish Plan first" in text

    env.cli("run", "--runbook", f"{runbooks}:plan", "--run-id", "3-Plan", "--resource", "r",
            "--parameter", "account=a")
    code, text = env.cli("run", "--set", path, "--run-id", "3", "--environment", "Test")
    assert code == EXIT_USAGE and "wasn't started from a set" in text


def test_a_group_changed_after_a_run_began(tmp_path: Path, runbooks: str) -> None:
    env, path = SetEnv(), _write(tmp_path / "sets", runbooks, region=True)
    groups = ("--groups-file", str(tmp_path / "groups.json"))
    assert env.cli("groups", "create", "Places", "Region=west", *groups)[0] == 0
    assert env.cli("groups", "use", "Places", "--set", path, "--everything", *groups)[0] == 0
    go = ("run", "--set", path, "--run-id", "1", "--environment", "Test", *groups)
    assert env.cli(*go)[0] == 2
    assert env.cli("groups", "set", "Places", "Region=east", *groups)[0] == 0
    code, text = env.cli(*go)
    assert code == 2, text
    assert _parameters(env, "apply", "1-Apply")["region"] == "west"


def test_group_picks_a_group_for_a_set_in_another_folder(
    tmp_path: Path, runbooks: str,
) -> None:
    env = SetEnv()
    here = _write(tmp_path / "sets", runbooks, region=True)
    there = _write(tmp_path / "agent", runbooks, region=True)
    groups = ("--groups-file", str(tmp_path / "groups.json"))
    env.cli("groups", "create", "Places", "Region=west", *groups)
    env.cli("groups", "use", "Places", "--set", here, "--everything", *groups)
    saved = (tmp_path / "groups.json").read_bytes()

    go = ("run", "--set", there, "--run-id", "1", "--environment", "Test", *groups)
    assert env.cli(*go)[0] == EXIT_USAGE
    code, text = env.cli(*go, "--group", "Places=Apply")
    assert code == 2, text
    assert _parameters(env, "apply", "1-Apply")["region"] == "west"
    assert (tmp_path / "groups.json").read_bytes() == saved


@pytest.mark.io
def test_the_panel_and_the_command_line_give_the_same_values(
    tmp_path: Path, runbooks: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write(tmp_path / "sets", runbooks)
    opened: list[Board] = []
    monkeypatch.setattr("astromech.panel.serve", lambda board, *_: opened.append(board))
    # There may be a real one on this computer.
    monkeypatch.setattr("astromech.panel.icon.running", lambda *_: None)
    assert main(["ui", "--set", path], environ={}, stdout=io.StringIO()) == 0
    board = opened[0]
    board.use(board.about()["page"], "Test")
    about = board.about()
    board.start(about["page"], {box["name"]: box["value"] for box in about["fields"]},
                about["resource"])
    until = time.monotonic() + 60
    while (panel := board.now())["state"] != "waiting":  # Apply starts by itself
        assert time.monotonic() < until, panel
        time.sleep(0.05)

    out = io.StringIO()
    args = ["--set", path, "--run-id", "5", "--store", "sqlite", "--sqlite-path",
            str(tmp_path / "other.db")]
    assert main(["run", *args, "--environment", "Test"], environ={}, stdout=io.StringIO()) == 2
    assert main(["status", *args, "--json"], environ={}, stdout=out) == 2
    line = json.loads(out.getvalue())["run"]

    plan_run = panel["parameters"]["from_run"]
    assert plan_run.startswith("panel-")
    expected = {name: value.replace(plan_run, "5-Plan")
                for name, value in panel["parameters"].items()}
    assert line["parameters"] == expected
    assert line["resource_id"] == panel["resource"]
