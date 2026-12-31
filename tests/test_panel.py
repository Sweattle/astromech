"""The panel: real runs of a small runbook, driven the way the page drives them."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.request import urlopen

import pytest

import astromech
from astromech import cli
from astromech.audit import StoredAuditRecord
from astromech.cli import EXIT_USAGE, main
from astromech.models import Box, Choice, CrewRole, Details, Link, Model
from astromech.panel import Board, Driver, Field, PanelServer, Refused
from astromech.panel.checks import Checks
from astromech.panel.crews import Crews
from astromech.panel.driver import Commands
from astromech.panel.kept import Kept
from astromech.panel.limits import (
    DROIDS, READERS, SPLICE, UNLIMITED, Limits, from_claude, from_codex, from_gemini,
    from_grok,
)
from astromech.panel.server import _PAGES
from astromech.panel.times import Times, read_times
from samples.cli.bounded_team.modellist import EFFORTS
from samples.cli.bounded_team.roles import MODELS

pytestmark = pytest.mark.io

# Its stages leave files behind, because every run is a program of its own.
# While there is a file named "hold", a stage stays at work: a test decides when it
# ends, so nothing depends on how fast this computer is.
RUNBOOK = '''
import time
from pathlib import Path
from astromech.models import Choice, Parameter, Reversibility, Stage
from astromech.operations import PreIssuanceFailure, ProviderTerminalFailure
from astromech.runner import Runbook

class Step:
    def __init__(self, name): self.name = name
    def observe(self, ctx): return "yes" if Path(self.name).exists() else "no"
    def desired(self, ctx): return "yes"
    def act(self, ctx):
        give_up = time.monotonic() + 120
        while Path("hold").exists():
            if time.monotonic() > give_up: raise RuntimeError("nobody let go")
            time.sleep(0.02)
        if Path("crash").exists(): raise RuntimeError("the network went away")
        if Path("fail").exists(): raise PreIssuanceFailure("it said no")
        if Path("refuse").exists(): raise ProviderTerminalFailure("quota exceeded")
        Path(self.name).write_text(ctx.parameters.get("who", "nobody"), encoding="utf-8")

class Read(Step):
    def for_approval(self, ctx): return Path("plan.txt").read_text(encoding="utf-8")

STAGES = [(Stage("look"), Step("looked")),
          (Stage("change", Reversibility.IRREVERSIBLE, gated=True), Step("changed"))]
runbook = Runbook("demo", STAGES, parameters=[
    Parameter("who", "Who it is for.", required=True),
    Parameter("size", "How big.", default="small")])
silent = Runbook("silent", STAGES)
reads = Runbook("reads", [(Stage("change", gated=True), Read("changed"))])
picks = Runbook("picks", [(Stage("look"), Step("looked"))], parameters=[
    Parameter("models", "Which AI does the work", default="One", choices=(
        Choice("One", "The first", "It is quick"), Choice("Two")))])
free = Runbook("free", [(Stage("look"), Step("looked")), (Stage("change"), Step("changed"))])
'''

Open = Callable[..., Driver]


@pytest.fixture
def open_panel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Open:
    """Run `astromech ui` up to the point where it would serve the page."""
    module = f"panel_demo_{tmp_path.name}"  # imports are remembered, so a name each
    (tmp_path / f"{module}.py").write_text(RUNBOOK, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(astromech.__file__).parents[1]))
    opened: list[Driver] = []
    monkeypatch.setattr("astromech.panel.serve", lambda board, *_: opened.append(board.driver))
    # There may be a real one on this computer.
    monkeypatch.setattr("astromech.panel.icon.running", lambda *_: None)

    def open_it(*argv: str, name: str = "runbook") -> Driver:
        out = io.StringIO()
        # The panel tells its runs where the droids are reached; this test is not one.
        before = os.environ.get("ASTROMECH_DROID_CONNECTIONS")
        try:
            code = main(["ui", f"--runbook={module}:{name}", *argv], environ={}, stdout=out)
            assert code == 0, out.getvalue()
            return opened[-1]
        finally:
            if before is None:
                os.environ.pop("ASTROMECH_DROID_CONNECTIONS", None)
            else:
                os.environ["ASTROMECH_DROID_CONNECTIONS"] = before

    return open_it


def _wait(driver: Driver, state: str) -> dict[str, Any]:
    until = time.monotonic() + 60
    while (now := driver.now())["state"] != state:
        assert time.monotonic() < until, f"still {now}"
        time.sleep(0.05)
    return now


def _log(driver: Driver) -> str:
    return "\n".join(line["text"] for line in driver.lines("")["lines"])


# A run, start to finish

def test_a_run_stops_for_a_yes_and_then_finishes(open_panel: Open, tmp_path: Path) -> None:
    driver = open_panel()
    assert driver.now()["buttons"] == ["start"]
    driver.start({"who": "Zo\u00eb \u4e2d", "size": ""}, " demo ")

    waiting = _wait(driver, "waiting")
    assert (waiting["stage"], waiting["resource"]) == ("change", "demo")
    assert waiting["parameters"] == {"who": "Zo\u00eb \u4e2d", "size": "small"}
    assert waiting["buttons"] == ["approve", "new"]
    assert not (tmp_path / "changed").exists()

    driver.approve(waiting["run_id"], "change")
    done = _wait(driver, "succeeded")
    assert done["run_id"] == waiting["run_id"] and done["buttons"] == ["new"]
    assert [stage["state"] for stage in done["stages"]] == ["completed", "completed"]
    assert done["stages"][1]["approved_by"] == driver.about()["user"]
    assert (tmp_path / "changed").read_text(encoding="utf-8") == "Zo\u00eb \u4e2d"
    assert "Stage 1 of 2: look done" in _log(driver) and "is done." in _log(driver)

    driver.new(done["run_id"])
    assert driver.now()["buttons"] == ["start"]
    assert driver.lines("")["lines"] == []


def test_opening_the_panel_starts_nothing(open_panel: Open, tmp_path: Path) -> None:
    before = sorted(tmp_path.iterdir())
    driver = open_panel("--parameter=who=me", "--resource=demo")
    assert driver.now()["run_id"] is None
    assert [field["value"] for field in driver.about()["fields"]] == ["me", "small"]
    assert [p for p in sorted(tmp_path.iterdir()) if p.name != "__pycache__"] == before


def test_a_run_goes_on_without_the_panel_that_started_it(open_panel: Open, tmp_path: Path) -> None:
    (tmp_path / "hold").touch()
    first = open_panel()
    first.start({"who": "me"}, "demo")
    run_id = first.now()["run_id"]
    until = time.monotonic() + 60
    while first.now()["resource"] is None:  # its first record isn't written yet
        assert time.monotonic() < until
        time.sleep(0.05)

    second = open_panel(f"--run-id={run_id}")
    now = second.now()
    assert now["state"] == "running" and "carry-on" not in now["buttons"]
    (tmp_path / "hold").unlink()
    assert _wait(second, "waiting")["parameters"]["who"] == "me"
    assert "look done" in _log(second)


def test_a_run_that_never_started_its_stage_can_carry_on(open_panel: Open, tmp_path: Path) -> None:
    (tmp_path / "fail").touch()
    driver = open_panel()
    driver.start({"who": "me"}, "demo")
    failed = _wait(driver, "failed")
    assert "it said no" in failed["message"]
    assert failed["buttons"] == ["carry-on", "new"]
    (tmp_path / "fail").unlink()
    driver.carry_on(failed["run_id"])
    assert _wait(driver, "waiting")["run_id"] == failed["run_id"]


def test_a_failed_stage_has_to_be_reopened_before_the_run_carries_on(
    open_panel: Open, tmp_path: Path,
) -> None:
    (tmp_path / "refuse").touch()
    driver = open_panel()
    driver.start({"who": "me"}, "demo")
    failed = _wait(driver, "failed")
    run_id = failed["run_id"]
    assert failed["buttons"] == ["new"]
    assert "quota exceeded" in failed["message"] and "reopen" in failed["message"]
    assert "astromech reopen" in failed["command"]
    with pytest.raises(Refused):
        driver.carry_on(run_id)

    (tmp_path / "refuse").unlink()
    [module] = tmp_path.glob("panel_demo_*.py")
    out = io.StringIO()  # what a person does with the command the page shows
    assert main(["reopen", f"--runbook={module.stem}:runbook", "--store=sqlite",
                 f"--run-id={run_id}", "--stage=look", "--by=op", "--reason=quota raised"],
                environ={}, stdout=out) == 0, out.getvalue()
    assert driver.now()["buttons"] == ["carry-on", "new"]
    driver.carry_on(run_id)
    assert _wait(driver, "waiting")["stage"] == "change"


def test_the_runbooks_own_log_says_who_is_talking(open_panel: Open, tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    folder.mkdir()
    driver = open_panel(f"--log-folder={folder}")
    driver.start({"who": "me"}, "demo")
    run_id = _wait(driver, "waiting")["run_id"]
    first = driver.lines("")
    assert {line["who"] for line in first["lines"]} == {"Run"}
    # The tiles show how each stage went, so only what they can't say is left.
    assert all(line["text"].startswith("WARNING: ") for line in first["lines"])

    said = ('<![LOG[Looking]LOG]!><time="08:51:07.600+480" date="12-23-2026" '
            'component="Coder" context="" type="1" thread="1" file="">\n')
    own = folder / f"{run_id}.log"
    own.write_text(said, encoding="utf-8")
    news = driver.lines(first["log"], first["after"])
    assert [(line["who"], line["text"]) for line in news["lines"]] == [("Coder", "Looking")]
    assert not news["restarted"]
    assert driver.lines(first["log"], news["after"])["lines"] == []

    own.write_text("", encoding="utf-8")  # it began again, so both logs come back whole
    again = driver.lines(first["log"], news["after"])
    assert again["restarted"] and len(again["lines"]) == len(first["lines"])


def _both_logs(tmp_path: Path, printed: str, own: Sequence[tuple[int, str]]) -> Driver:
    """A run with these printed lines, and these in its own log at this many seconds."""
    driver = _with_status(tmp_path, outcome="failed")
    folder = tmp_path / "logs"
    folder.mkdir()
    driver._log_folder, driver._run_id = folder, "run-1"
    driver._log = driver._log_for("run-1")
    driver._log.parent.mkdir(parents=True, exist_ok=True)
    driver._log.write_text(printed, encoding="utf-8")
    began = datetime(2026, 1, 1, tzinfo=timezone.utc).astimezone()
    (folder / "run-1.log").write_text("".join(
        f'<![LOG[{text}]LOG]!><time="{at:%H:%M:%S}.000+0" date="{at:%m-%d-%Y}" component="Coder" '
        'context="" type="1" thread="1" file="">\n'
        for seconds, text in own for at in [began + timedelta(seconds=seconds)]), encoding="utf-8")
    return driver


def test_from_the_start_both_logs_are_in_the_order_things_happened(tmp_path: Path) -> None:
    driver = _both_logs(tmp_path, "\n".join([
        "WARNING: first of all", "Stage 1 of 2: a started", "a printed this", "Stage 1 of 2: a done in 5s",
        "Stage 2 of 2: b started", "ERROR astromech.runner: it broke", "Traceback",
        "Stage 2 of 2: b stopped after 2s, outcome unknown: it broke", "ERROR: look", ""]),
        [(2, "in a"), (12, "in b"), (13, "in b too")])
    driver._read_trail = lambda run_id: _trail(
        (0, "run-started"), (1, "stage-intent-recorded", "a"), (6, "stage-completed", "a"),
        (10, "stage-intent-recorded", "b"), (14, "stage-error", "b"))
    lines = driver.lines("")["lines"]
    assert [(line["who"], line["text"], line["level"]) for line in lines] == [
        ("Run", "WARNING: first of all", 2), ("Run", "a printed this", 1), ("Coder", "in a", 1),
        ("Run", "ERROR astromech.runner: it broke", 3), ("Run", "Traceback", 1),
        ("Coder", "in b", 1), ("Coder", "in b too", 1),
        ("Run", "Stage 2 of 2: b stopped after 2s, outcome unknown: it broke", 1),
        ("Run", "ERROR: look", 3)]
    driver._read_trail = lambda run_id: []  # nobody knows when: they are all there still
    assert len(driver.lines("")["lines"]) == len(lines)


def test_the_scomp_trace_window_has_every_line_the_monitor_does(tmp_path: Path) -> None:
    driver = _both_logs(tmp_path, "WARNING: careful\nStage 1 of 1: a started\n", [(1, "hello")])
    board = Board(driver)
    first = board.trace("0")
    assert first["log"] == str(tmp_path / "logs" / "run-1.log") and not first["restarted"]
    assert first["lines"] == board.lines("", (0, 0))["lines"]
    assert [line["text"] for line in first["lines"]] == ["WARNING: careful", "hello"]
    assert board.trace(first["position"])["lines"] == []
    assert driver._log is not None
    with driver._log.open("a", encoding="utf-8") as file:
        file.write("ERROR: it broke\n")
    news = board.trace(first["position"])
    assert [line["text"] for line in news["lines"]] == ["ERROR: it broke"] and not news["restarted"]
    driver._log.write_text("", encoding="utf-8")
    again = board.trace(news["position"])
    assert again["restarted"] and [line["text"] for line in again["lines"]] == ["hello"]
    assert Board().trace("0")["lines"] == [] and Board().trace("5,5")["restarted"]


def test_a_run_id_cannot_point_at_another_log(tmp_path: Path) -> None:
    (tmp_path / "secret.log").write_text("hidden\n", encoding="utf-8")
    (tmp_path / "logs").mkdir()
    driver = _with_status(tmp_path, outcome="failed")
    driver._log_folder = tmp_path / "logs"
    driver._run_id = "../secret"
    assert driver.lines("")["lines"] == []


# When a button must not work

def test_a_missing_parameter_gives_the_boxes_back(open_panel: Open) -> None:
    driver = open_panel()
    driver.start({"who": ""}, "demo")
    until = time.monotonic() + 60
    while driver.now()["state"] != "ready":
        assert time.monotonic() < until
        time.sleep(0.05)
    now = driver.now()
    assert "missing required parameter(s): who" in now["message"]
    assert (now["run_id"], now["buttons"]) == (None, ["start"])


def test_the_boxes_are_checked(open_panel: Open) -> None:
    driver = open_panel()
    with pytest.raises(Refused, match="acts on"):
        driver.start({"who": "me"}, "  ")
    with pytest.raises(Refused, match="no parameter called colour"):
        driver.start({"colour": "red"}, "demo")
    assert driver.now()["run_id"] is None


def test_a_runbook_that_changed_since_the_panel_opened_is_not_started(
    open_panel: Open, tmp_path: Path,
) -> None:
    driver = open_panel()
    [module] = tmp_path.glob("panel_demo_*.py")
    module.write_text(RUNBOOK + "\n# changed\n", encoding="utf-8")
    with pytest.raises(Refused, match="changed since the panel opened"):
        driver.start({"who": "me"}, "demo")
    module.write_text("not python", encoding="utf-8")
    with pytest.raises(Refused, match="can't be loaded"):
        driver.start({"who": "me"}, "demo")
    assert driver.now()["run_id"] is None


def test_a_runbook_that_changed_while_waiting_is_not_approved(
    open_panel: Open, tmp_path: Path,
) -> None:
    driver = open_panel()
    driver.start({"who": "me"}, "demo")
    waiting = _wait(driver, "waiting")
    [module] = tmp_path.glob("panel_demo_*.py")
    module.write_text(RUNBOOK + "\n# changed\n", encoding="utf-8")
    with pytest.raises(Refused, match="changed"):
        driver.approve(waiting["run_id"], "change")
    assert driver.now()["stages"][1]["approved_by"] is None
    assert not (tmp_path / "changed").exists()


def test_a_yes_is_only_taken_for_what_was_read(open_panel: Open, tmp_path: Path) -> None:
    driver = open_panel(name="reads")
    driver.start({}, "demo")
    waiting = _wait(driver, "waiting")
    run_id = waiting["run_id"]
    assert waiting["buttons"] == ["new"] and "plan.txt" in waiting["message"]
    with pytest.raises(Refused):  # there is nothing to read
        driver.approve(run_id, "change")

    (tmp_path / "plan.txt").write_text("Delete one", encoding="utf-8")
    waiting = driver.now()
    assert (waiting["for_approval"], waiting["message"]) == ("Delete one", None)
    (tmp_path / "plan.txt").write_text("Delete all", encoding="utf-8")
    with pytest.raises(Refused, match="Read it again"):
        driver.approve(run_id, "change", "Delete one")
    assert not (tmp_path / "changed").exists()
    driver.approve(run_id, "change", "Delete all")
    _wait(driver, "succeeded")


def test_an_out_of_date_page_cannot_approve(open_panel: Open) -> None:
    driver = open_panel()
    driver.start({"who": "me"}, "demo")
    run_id = _wait(driver, "waiting")["run_id"]
    with pytest.raises(Refused):
        driver.approve(run_id, "look")
    with pytest.raises(Refused):
        driver.approve("another-run", "change")
    with pytest.raises(Refused):
        driver.carry_on(run_id)
    with pytest.raises(Refused, match="already a run"):
        driver.start({"who": "me"}, "demo")
    assert driver.now()["stages"][1]["approved_by"] is None


def _with_status(tmp_path: Path, **status: Any) -> Driver:
    stage = {"id": "change", "state": "in-progress", "approved_by": None,
             "reversibility": "irreversible"}
    answer = {"stage": "change", "stages": [stage], "resource_id": "demo", "message": "look",
              "run": {"parameters": {}}, "runbook_version": {"state": "ok"}, **status}
    return Driver(
        runbook_id="demo", version="1", stages=[stage], fields=[Field("who")],
        lists_parameters=True, resource="", user="me", folder=tmp_path, run_id="7",
        commands=Commands([], [], {}, lambda *words: " ".join(words)),
        read_status=lambda run_id: answer)


def test_nobody_can_carry_on_from_the_page_when_the_outcome_is_unknown(tmp_path: Path) -> None:
    driver = _with_status(tmp_path, outcome="indeterminate")
    now = driver.now()
    assert (now["state"], now["buttons"], now["command"]) == ("unknown", ["new"], "status 7")
    with pytest.raises(Refused):
        driver.carry_on("7")


def _change(state: str) -> dict[str, Any]:
    return {"id": "change", "state": state, "approved_by": "ann",
            "reversibility": "irreversible"}


def test_a_failure_is_told_without_the_ledgers_word_for_it(tmp_path: Path) -> None:
    driver = _with_status(tmp_path, outcome="failed", message="lro-failed: the disk is full")
    assert driver.now()["message"].startswith("the disk is full")


def test_a_failed_stage_that_cant_be_undone_says_to_check_first(tmp_path: Path) -> None:
    now = _with_status(tmp_path, outcome="failed", stages=[_change("failed")]).now()
    assert (now["buttons"], now["command"]) == (["new"], "reopen 7 --stage=change")
    assert "can't be undone, so reopening it also needs --confirm-irreversible" in now["message"]


@pytest.mark.parametrize("state", ["intended", "not-started"])
def test_a_stage_that_is_not_under_way_can_carry_on_even_if_it_cant_be_undone(
    tmp_path: Path, state: str,
) -> None:
    now = _with_status(tmp_path, outcome="indeterminate", stages=[_change(state)]).now()
    assert (now["buttons"], now["command"]) == (["carry-on", "new"], None)
    assert "does it again" not in now["message"]


def test_a_stage_that_can_be_undone_is_done_again_after_a_crash(
    open_panel: Open, tmp_path: Path,
) -> None:
    driver = open_panel()
    (tmp_path / "crash").touch()
    driver.start({"who": "me"}, "demo")
    crashed = _wait(driver, "unknown")
    assert (crashed["stage"], crashed["buttons"], crashed["command"]) == (
        "look", ["carry-on", "new"], None)
    assert '"look" can be undone, so Carry on does it again.' in crashed["message"]
    (tmp_path / "crash").unlink()
    driver.carry_on(crashed["run_id"])
    assert _wait(driver, "waiting")["stage"] == "change"


def _wait_for(driver: Driver, button: str) -> str:
    until = time.monotonic() + 60
    while button not in (now := driver.now())["buttons"]:
        assert time.monotonic() < until, f"still {now}"
        time.sleep(0.05)
    return str(now["run_id"])


def test_a_run_can_be_paused_between_stages(open_panel: Open, tmp_path: Path) -> None:
    driver = open_panel(name="free")
    (tmp_path / "hold").touch()
    driver.start({}, "demo")
    _wait_for_stage(driver, "look")
    run_id = _wait_for(driver, "pause")
    driver.pause(run_id)
    driver.keep_going(_wait_for(driver, "keep-going"))
    driver.pause(_wait_for(driver, "pause"))
    (tmp_path / "hold").unlink()  # the stage ends only now, with the pause asked for

    paused = _wait(driver, "paused")
    assert (paused["stage"], paused["buttons"]) == ("change", ["carry-on", "new"])
    assert [stage["state"] for stage in paused["stages"]] == ["completed", "not-started"]
    assert "asked for a pause" in paused["message"]
    assert open_panel(f"--run-id={run_id}", name="free").now()["state"] == "paused"

    (tmp_path / "hold").touch()
    driver.carry_on(run_id)
    last = _wait_for_stage(driver, "change")
    assert last["buttons"] == []  # nothing comes after it
    (tmp_path / "hold").unlink()
    assert _wait(driver, "succeeded")["message"] is None


def _wait_for_stage(driver: Driver, stage: str) -> dict[str, Any]:
    until = time.monotonic() + 60
    while True:
        now = driver.now()
        states = {each["id"]: each.get("state") for each in now["stages"]}
        if now["since"] is not None and states.get(stage) == "in-progress":
            return now
        assert now["stage"] in (None, stage) and time.monotonic() < until, f"still {now}"
        time.sleep(0.05)


def test_a_run_of_older_code_shows_how_to_accept_the_change(tmp_path: Path) -> None:
    now = _with_status(tmp_path, outcome="waiting-for-approval",
                       runbook_version={"state": "changed"}).now()
    assert (now["state"], now["buttons"], now["command"]) == ("changed", ["new"], "repin 7")


def test_an_approval_that_was_not_carried_on_can_be(tmp_path: Path) -> None:
    now = _with_status(tmp_path, outcome="waiting-for-approval",
                       stages=[{"id": "change", "approved_by": "Ann"}]).now()
    assert now["buttons"] == ["carry-on", "new"] and "Ann approved change" in now["message"]


def test_run_ids_that_look_alike_get_logs_of_their_own(tmp_path: Path) -> None:
    driver = _with_status(tmp_path, outcome="failed")
    logs = {driver._log_for(run_id) for run_id in ("a/b", "a_b", "../a_b", "A" * 300)}
    assert len(logs) == 4 and {log.parent for log in logs} == {tmp_path}


# How long things take

def _trail(*rows: tuple[Any, ...]) -> list[StoredAuditRecord]:
    began = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [StoredAuditRecord({
        "action": row[1], "stage": row[2] if len(row) > 2 else None,
        "emitted_at": (began + timedelta(seconds=row[0])).isoformat()}, "", "") for row in rows]


def test_waiting_for_a_yes_is_not_counted_as_work() -> None:
    times = read_times(_trail(
        (0, "run-started"), (1, "stage-intent-recorded", "a"), (4, "stage-completed", "a"),
        (5, "stage-waiting-for-approval", "b"), (5, "run-waiting-for-approval", "b"),
        (3600, "approval-recorded", "b"), (3601, "run-started"),
        (3602, "stage-intent-recorded", "b"), (3603, "stage-completed", "b"),
        (3604, "run-succeeded")), going=False)
    assert times == Times(worked=8)


def test_a_stretch_that_was_cut_off_ends_at_its_last_record() -> None:
    cut_off = [(0, "run-started"), (2, "stage-completed", "a"), (3, "stage-intent-recorded", "b")]
    assert read_times(_trail(*cut_off), going=False).worked == 3
    again = _trail(*cut_off, (900, "run-started"), (904, "stage-completed", "b"))
    times = read_times(again, going=True)
    assert times.worked == 3
    assert times.since == datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc)


def test_the_page_gets_times_from_real_runs(open_panel: Open, tmp_path: Path) -> None:
    driver = open_panel()
    ready = driver.now()
    assert (ready["worked"], ready["since"]) == (0, None)
    (tmp_path / "hold").touch()
    driver.start({"who": "me"}, "demo")
    until = time.monotonic() + 60
    while (going := driver.now())["since"] is None:
        assert time.monotonic() < until
        time.sleep(0.05)
    assert going["state"] == "running"
    time.sleep(2)  # it has been at work since before this, so for 2 seconds at least
    (tmp_path / "hold").unlink()
    waiting = _wait(driver, "waiting")
    assert waiting["since"] is None and waiting["worked"] >= 2


# Tokens, and the Droid hold

def test_the_page_gets_the_tokens_a_run_wrote_down(open_panel: Open, tmp_path: Path) -> None:
    driver = open_panel(f"--log-folder={tmp_path}", name="free")
    assert driver.usage() is None
    driver.start({}, "demo")
    run_id = _wait(driver, "succeeded")["run_id"]
    assert driver.usage() is None  # it has no agents
    file = tmp_path / f"{run_id}.usage.json"
    file.write_text(json.dumps({"agents": {"Plan": 30, "Code": 10}, "read": 200,
                                "cached": 150, "limit": 3}), encoding="utf-8")
    shown: dict[str, Any] = {
        "agents": [{"name": "Plan", "tokens": 30}, {"name": "Code", "tokens": 10}],
        "cached": 75, "limit": 3}
    shown["written"] = file.stat().st_mtime
    assert driver.usage() == {**shown, "last": False}
    driver.new(run_id)
    assert driver.usage() == {**shown, "last": True}
    # Before a run, a set shows its last job up to where that ended.
    board = Board.__new__(Board)
    later = {**shown, "last": True, "written": shown["written"] + 1}
    board._drivers = [driver, SimpleNamespace(usage=lambda: later)]  # type: ignore[list-item]
    assert board._usage(0, running=False) == later
    assert board._usage(0, running=True) == {**shown, "last": True}
    for broken in ("{", "[]", '{"agents": 1}', '{"agents": {"Plan": "x"}}'):
        file.write_text(broken, encoding="utf-8")
        assert driver.usage() is None


def test_only_ais_the_panel_knows_get_a_droid(open_panel: Open, tmp_path: Path) -> None:
    assert open_panel(name="picks").droids() is None  # plain buttons do
    driver = _with_status(tmp_path, outcome="succeeded")
    assert driver.droids() is None
    driver._fields = (Field("models", value="Codex", choices=(
        Choice("ClaudeCode", "CC-2"), Choice("Codex", "C0-DX"), Choice("Grok", "GR-0K"),
        Choice("Gemini", "GM-N1"))),)
    droids = driver.droids()
    assert droids is not None and droids["value"] == "Codex"
    assert [choice["name"] for choice in droids["choices"]] == [
        "CC-2", "C0-DX", "GR-0K", "GM-N1"]
    driver._fields = (Field("models", choices=(Choice("Codex"), Choice(SPLICE))),)
    assert driver.droids() is not None
    driver._fields = (Field("models", choices=(Choice("Codex"), Choice("Else"))),)
    assert driver.droids() is None


PANEL = Path(astromech.__file__).parent / "panel"


def test_every_ai_the_panel_knows_has_a_droid_and_so_does_splice() -> None:
    script = (PANEL / "droidhold.js").read_text(encoding="utf-8")
    droids = re.search(r"^  const DROIDS = \{.*?^  \};", script, re.M | re.S)
    assert droids is not None
    names = set(re.findall(r"^    (\w+): \{", droids[0], re.M))
    assert names == DROIDS
    for name in names:
        assert (PANEL / "parts" / f"droid-{name}.webp").is_file()


def test_the_page_and_the_build_team_have_the_same_efforts() -> None:
    script = (PANEL / "modelpicker.js").read_text(encoding="utf-8")
    [levels] = re.findall(r"^  const LEVELS = (\[.*?\]);", script, re.M)
    assert json.loads(levels) == list(EFFORTS)


def test_a_droids_details_reach_the_page(tmp_path: Path) -> None:
    driver = _with_status(tmp_path, outcome="succeeded")
    details = Details("Codex", "Made by OpenAI", (("Coder", "GPT", "high effort"),), "A note")
    driver._fields = (Field("models", choices=(
        Choice("Codex", "C0-DX", details=details), Choice("Grok", "GR-0K"))),)
    droids = driver.droids()
    assert droids is not None
    codex, grok = (choice["details"] for choice in json.loads(json.dumps(droids))["choices"])
    assert codex == {"title": "Codex", "maker": "Made by OpenAI",
                     "rows": [["Coder", "GPT", "high effort"]], "note": "A note"}
    assert grok["rows"] == []


def _settled(checks: Checks, given: dict[str, Any]) -> dict[str, str]:
    until = time.monotonic() + 10
    while (known := checks.of(given, ask=False))["asking"]:
        assert time.monotonic() < until
        time.sleep(0.01)
    return dict(known["problems"])


def test_only_a_sure_no_is_a_problem() -> None:
    def cannot_tell() -> str:
        raise OSError("offline")

    checks = Checks()
    given = {"Codex": lambda: "", "Grok": lambda: "Grok is signed out", "Gemini": cannot_tell}
    assert checks.of(given, ask=False) == {"problems": {}, "asking": False}  # it asks nobody
    checks.of(given, ask=True)
    assert _settled(checks, given) == {"Grok": "Grok is signed out"}


def test_checks_run_side_by_side_one_at_a_time_each_and_nobody_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both, finish, calls = threading.Barrier(3, timeout=10), threading.Event(), []

    def check(name: str) -> Callable[[], str]:
        def run() -> str:
            calls.append(name)
            both.wait()
            finish.wait(10)
            return ""
        return run

    checks, given = Checks(), {"Codex": check("Codex"), "Grok": check("Grok")}
    for _ in range(3):
        assert checks.of(given, ask=True) == {"problems": {}, "asking": True}
    both.wait()  # both are going at once
    with monkeypatch.context() as later:
        later.setattr("astromech.panel.checks._WAIT_SECONDS", -1)
        assert checks.of(given, ask=True) == {"problems": {}, "asking": False}
    finish.set()
    assert _settled(checks, given) == {}
    checks.of(given, ask=True)  # a moment later the answer is used again
    assert sorted(calls) == ["Codex", "Grok"]


def test_signing_in_while_a_check_is_going_is_noticed() -> None:
    began, finish, said = threading.Event(), threading.Event(), ["Signed out", ""]

    def check() -> str:
        answer = said.pop(0)
        began.set()
        finish.wait(10)
        return answer

    checks, given = Checks(), {"Grok": check}
    checks.of(given, ask=True)
    assert began.wait(10)
    checks.of(given, ask=True)  # back at the window, signed in
    finish.set()
    assert _settled(checks, given) == {} and not said


def test_a_problem_that_was_put_right_goes_away() -> None:
    said, go = ["Signed out"], threading.Event()
    go.set()

    def check() -> str:
        go.wait(10)
        return said[0]

    checks, given = Checks(), {"Grok": check}
    checks.of(given, ask=True)
    assert _settled(checks, given) == {"Grok": "Signed out"}
    said[0] = ""
    go.clear()
    assert checks.of(given, ask=True) == {"problems": {"Grok": "Signed out"}, "asking": True}
    go.set()
    assert _settled(checks, given) == {}


def test_a_check_stays_out_of_the_page_and_out_of_what_a_choice_is(tmp_path: Path) -> None:
    lock = threading.Lock()  # something that can't be copied

    def check() -> str:
        with lock:
            return "Out"

    assert Choice("Codex", check=check) == Choice("Codex")
    assert hash(Choice("Codex", check=check)) == hash(Choice("Codex"))
    assert "check" not in repr(Choice("Codex", check=check))
    driver = _with_status(tmp_path, outcome="succeeded")
    assert Board(driver).checks(True) == {"problems": {}, "asking": False}  # it has no droids
    driver._fields = (Field("models", choices=(Choice("Codex", check=check), Choice("Grok"))),)
    assert driver.checks() == {"Codex": check}
    for shown in (driver.about(), driver.droids()):
        assert '"check"' not in json.dumps(shown)


def _with_models(tmp_path: Path, *found: Model) -> tuple[Driver, list[str]]:
    """A droid that says which models it has, and a note of each time it was asked."""
    asked: list[str] = []

    def models() -> list[Model]:
        asked.append("Codex")
        if not found:
            raise RuntimeError("a runbook can raise anything")
        return list(found)

    role = CrewRole("coder", "Coder", "Writes the code", "sol", "medium", "")
    choice = Choice("Codex", "C0-DX", crew=(role,), models=models)
    assert choice == replace(choice, models=None) and "models=" not in repr(choice)
    driver = _with_status(tmp_path, outcome="succeeded")
    driver._fields = (Field("models", choices=(choice, Choice("Grok"))), Field("crew"))
    return driver, asked


def test_a_droids_models_are_asked_for_once(tmp_path: Path) -> None:
    driver, asked = _with_models(tmp_path, Model("sol", "Sol", "Fast", ("low",), "newer-sol"))
    board = Board(driver)
    for _ in range(2):
        assert board.models("Codex") == {"models": [{
            "value": "sol", "name": "Sol", "description": "Fast", "efforts": ("low",),
            "newer": "newer-sol"}]}
        assert board.models("Grok") == board.models("Else") == {"models": []}
    assert asked == ["Codex"]
    # The page gets the crew with the droid, and the models only when it asks.
    droids = json.loads(json.dumps(driver.droids()))
    assert droids["choices"][0]["crew"][0]["model"] == "sol"
    assert all("models" not in choice for choice in droids["choices"])


def test_a_droid_that_cannot_say_which_models_it_has_is_no_trouble(tmp_path: Path) -> None:
    driver, asked = _with_models(tmp_path)
    board = Board(driver)
    for _ in range(2):
        assert board.models("Codex") == {"models": []}
    assert asked == ["Codex"]  # its silence is remembered too
    driver._fields = ()
    assert Board(driver).models("Codex") == {"models": []}


def test_the_crew_is_of_the_same_run_as_the_droid(tmp_path: Path) -> None:
    driver, _ = _with_models(tmp_path)

    def shown(parameters: dict[str, str], remember: bool = True) -> tuple[str, str]:
        driver._fields = (replace(driver._fields[0], value="Grok", remember=remember),)
        driver._read_status = lambda run_id: {
            "run": {"parameters": parameters}, "stages": [], "outcome": "succeeded",
            "stage": None, "resource_id": "demo", "message": ""}
        droids = driver.droids()
        assert droids is not None
        return droids["value"], droids["crew"]

    changed = {"models": "Codex", "crew": "coder=sol:low"}
    assert shown(changed) == ("Codex", "coder=sol:low")  # the run that is showing
    driver._run_id = None
    driver._recent_runs = lambda most: ["6"]
    assert shown(changed) == ("Codex", "coder=sol:low")  # the last job's
    assert shown(changed, remember=False) == ("Grok", "")
    gone = {"models": "Gone", "crew": "coder=old:low"}  # it can't be picked now
    assert shown(gone) == ("Grok", "")


def test_picks_are_kept_for_the_next_panel(tmp_path: Path) -> None:
    driver, _ = _with_models(tmp_path)
    path = tmp_path / "new" / "droid-crews.json"

    def kept() -> object:
        return Board(driver, crews=path).about()["droids"]["kept"]

    assert kept() == {}
    Board(driver, crews=path).keep_crew("Codex", "coder=sol:low")
    Board(driver, crews=path).keep_crew(SPLICE, "coder=Codex/sol:low")
    assert kept() == {"Codex": "coder=sol:low", SPLICE: "coder=Codex/sol:low"}
    Board(driver, crews=path).keep_crew("Codex", "")
    assert kept() == {SPLICE: "coder=Codex/sol:low"}
    path.write_text('{"Splice": "coder=Grok/grok:low"}', encoding="utf-8-sig")  # as Notepad may
    assert kept() == {SPLICE: "coder=Grok/grok:low"}
    for broken in ("not JSON", "[]", '{"Splice": 1}'):
        path.write_text(broken, encoding="utf-8")
        assert kept() == {}
    Board(driver).keep_crew("Codex", "coder=sol:low")  # with nowhere to keep them
    assert Board(driver).about()["droids"]["kept"] == {}


@pytest.mark.parametrize("broken", ["read_text", "write_text"])
def test_picks_that_cannot_be_saved_leave_the_others_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str,
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise PermissionError("another program has it open")

    crews = Crews(tmp_path / "droid-crews.json")
    crews.keep("Codex", "coder=sol:low")
    with monkeypatch.context() as for_now:
        for_now.setattr(Path, broken, fail)
        with pytest.raises(PermissionError):
            crews.keep("Grok", "coder=grok:low")
        if broken == "read_text":
            assert crews.all() == {}
    assert crews.all() == {"Codex": "coder=sol:low"}
    assert [file.name for file in tmp_path.iterdir()] == ["droid-crews.json"]


# -- where the droids are reached ----------------------------------------------- #

class _Pretend:
    """A connection of no AI in particular: the panel knows only this much of any."""

    def __init__(self) -> None:
        self.model = ""
        self.given: list[Mapping[str, str]] = []
        self.busy: Callable[[], None] = lambda: None

    def usual(self) -> str:
        return self.model

    def show(self) -> Link:
        return Link(bool(self.model), "Connected", "", (Box("key", "Key", secret=True, kept=True),),
                    (Model("m1", "M1"),), self.model)

    def connect(self, given: Mapping[str, str]) -> Link:
        self.busy()
        self.given.append(given)
        return self.choose("m1")

    def choose(self, model: str) -> Link:
        self.model = model
        return self.show()


def _connecting(tmp_path: Path, **more: Any) -> tuple[Driver, _Pretend]:
    link = _Pretend()
    driver = _with_status(tmp_path, outcome="succeeded")
    roles = (CrewRole("coder", "Coder", "", "", "high"), CrewRole("other", "Other", "", "own", "low"))
    driver._fields = (Field("models", choices=(
        Choice("Qwen", crew=roles, connection=link, **more), Choice("Codex", crew=roles))),)
    return driver, link


def test_a_droid_is_connected_without_the_panel_knowing_how(tmp_path: Path) -> None:
    driver, link = _connecting(tmp_path)
    board = Board(driver)

    def shown() -> list[dict[str, Any]]:
        choices: list[dict[str, Any]] = board.about()["droids"]["choices"]
        return choices

    assert [(one["connects"], [role["model"] for role in one["crew"]]) for one in shown()] == [
        (True, ["", "own"]), (False, ["", "own"])]
    assert "connection" not in json.dumps(shown())
    said = board.connect("Qwen", {"key": "k"})
    assert said["on"] and said["boxes"][0]["kept"] and link.given == [
        {"key": "k"}]
    assert [role["model"] for role in shown()[0]["crew"]] == ["m1", "own"]  # only where none was
    assert board.choose_model("Qwen", "m2")["model"] == "m2" == board.connection("Qwen")["model"]
    with pytest.raises(Refused, match="has no connection to set"):
        board.connection("Codex")
    with pytest.raises(Refused, match="has no connection to set"):
        board.connect("Nobody", {})


def test_the_panel_goes_on_while_a_droid_is_being_connected(tmp_path: Path) -> None:
    driver, link = _connecting(tmp_path)
    board = Board(driver)
    free: list[bool] = []

    def look() -> None:
        free.append(board._lock.acquire(blocking=False))
        if free[-1]:
            board._lock.release()

    def busy() -> None:
        other = threading.Thread(target=look)  # the page asks on another thread
        other.start()
        other.join()

    link.busy = busy
    board.connect("Qwen", {})
    assert free == [True]


def test_a_connection_cannot_change_under_a_run(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    driver, link = _connecting(tmp_path)
    state = {"state": "running"}
    monkeypatch.setattr(driver, "now", lambda: state)
    board = Board(driver)
    with pytest.raises(Refused, match="A run is going"):
        board.connect("Qwen", {})
    with pytest.raises(Refused, match="A run is going"):
        board.choose_model("Qwen", "m1")
    assert link.model == ""
    state["state"] = "failed"
    assert board.connect("Qwen", {})["on"]


def test_what_was_known_of_a_droid_is_asked_again_once_it_is_connected(tmp_path: Path) -> None:
    has, problem = ["old"], [""]
    driver, _ = _connecting(
        tmp_path, models=lambda: [Model(has[0], has[0])], check=lambda: problem[0])
    board = Board(driver)

    def known() -> tuple[list[str], dict[str, str]]:
        board.checks(ask=True)
        while (said := board.checks(ask=False))["asking"]:
            time.sleep(.01)
        return [one["value"] for one in board.models("Qwen")["models"]], said["problems"]

    assert known() == (["old"], {})
    has[0], problem[0] = "new", "it broke"
    assert known() == (["old"], {})  # a good answer is good for a while
    board.connect("Qwen", {})
    assert known() == (["new"], {"Qwen": "it broke"})


def test_a_check_that_was_going_when_its_droid_was_connected_is_made_again() -> None:
    checks, going, go_on = Checks(), threading.Event(), threading.Event()
    answers = ["", "it broke"]

    def check() -> str:
        said = answers.pop(0)
        going.set()
        assert go_on.wait(10)
        return said

    checks.of({"Qwen": check}, True)
    assert going.wait(10)
    checks.forget([check])
    go_on.set()
    while checks.of({"Qwen": check}, False)["asking"]:
        time.sleep(.01)
    assert checks.of({"Qwen": check}, False)["problems"] == {"Qwen": "it broke"}


def test_an_answer_from_before_it_was_forgotten_is_not_kept() -> None:
    kept = Kept()

    def old() -> list[str]:
        kept.forget("Qwen")  # the setup changes while this is on its way
        return ["old"]

    assert kept.of("Qwen", old) == ["old"]
    assert kept.of("Qwen", lambda: ["new"]) == ["new"]
    assert kept.of("Qwen", lambda: ["newer"]) == ["new"]


def test_splice_is_a_mix_of_the_others() -> None:
    splice = next(choice for choice in MODELS.choices if choice.value == SPLICE)
    ais = [one for one in MODELS.choices if one.crew and one is not splice]
    assert SPLICE not in READERS
    # Splice mixes the AIs that have crews of their own: the readers, and the two that
    # have to be connected.
    assert {choice.value for choice in ais} == set(READERS) | set(UNLIMITED)
    assert {role.ai for role in splice.crew} <= {choice.value for choice in ais}
    assert not any(role.ai for choice in ais for role in choice.crew)


def test_the_page_does_what_it_should() -> None:
    """Runs the page's own scripts. What each part of this tries is in panel_page.js."""
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("Node isn't installed, so nothing tested the panel's page")
        pytest.skip("needs Node, to run the panel's page: https://nodejs.org")
    ran = subprocess.run([node, str(Path(__file__).with_name("panel_page.js"))],
                         capture_output=True, encoding="utf-8", timeout=60)
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_the_runner_refuses_a_droid_the_runbook_does_not_have(open_panel: Open, tmp_path: Path) -> None:
    driver = open_panel(name="picks")
    driver.start({"models": "Splice"}, "demo")
    message = _wait(driver, "ready")["message"]
    assert message.endswith("was not started: models must be One or Two, not 'Splice'")
    assert not (tmp_path / "looked").exists()


def _parts_the_page_names() -> set[str]:
    named: set[str] = set()
    for file in [*PANEL.glob("*.css"), *PANEL.glob("*.js"), PANEL / "page.html"]:
        named.update(re.findall(r"parts/([\w-]+\.(?:webp|png|mp3))", file.read_text(encoding="utf-8")))
    page = (PANEL / "page.js").read_text(encoding="utf-8")
    [sounds] = re.findall(r"^const SOUNDS = \{(.*)\};", page, re.M)
    named.update(f"droid-{name}.{'wav' if name == 'tick' else 'mp3'}" for name in re.findall(r"(\w+):", sounds))
    machine = (PANEL / "droidmachine.js").read_text(encoding="utf-8")
    [pictures] = re.findall(r"^\s*\[(\"droid-hold\".*?), \.\.\.names", machine, re.M)
    named.update(f"{name}.webp" for name in re.findall(r'"([\w-]+)"', pictures))
    return named


def test_the_bay_does_not_restyle_the_other_parts() -> None:
    # The Droid hold is inside the bay, so a class that both use would change how it looks.
    def classes(sheet: Path) -> set[str]:
        rules = re.sub(r"url\([^)]*\)|/\*.*?\*/", "", sheet.read_text(encoding="utf-8"), flags=re.S)
        return set(re.findall(r"\.([a-zA-Z][\w-]*)", rules))

    bay = classes(PANEL / "bay.css")
    others = set().union(*(classes(sheet) for sheet in PANEL.glob("*.css") if sheet.name != "bay.css"))
    # These only say how a part is, and bay.css always names the part as well.
    assert bay & others == {"failed", "left", "none"}


def test_every_file_the_page_needs_is_installed_with_it() -> None:
    project = tomllib.loads((PANEL.parents[2] / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = project["tool"]["setuptools"]["package-data"]["astromech.panel"]
    packed = {file for pattern in patterns for file in PANEL.glob(pattern)}
    assert {PANEL / file for file, _ in _PAGES.values()} <= packed
    assert {PANEL / "parts" / name for name in _parts_the_page_names()} <= packed


def test_each_app_icon_is_the_size_it_says_and_is_served() -> None:
    icons = {icon.stem: icon for icon in (PANEL / "parts").glob("app-icon-*.png")}
    sizes = (16, 24, 32, 48, 64, 128, 192, 256, 512)
    assert set(icons) == {f"app-icon-{size}" for size in sizes} | {
        "app-icon-maskable-192", "app-icon-maskable-512"}
    for name, icon in icons.items():
        size = int(name.rpartition("-")[2]).to_bytes(4, "big")
        assert icon.read_bytes()[:24] == b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + size + size
        assert _PAGES[f"/parts/{icon.name}"] == (f"parts/{icon.name}", "image/png")


def test_the_droid_hold_has_nothing_the_pages_own_policy_blocks() -> None:
    for name in ("droidhold.js", "droidhologram.js", "droidmachine.js", "droidhold.css",
                 "modelpicker.js", "modelpicker.css", "connection.js", "bay.js", "bay.css", "page.html"):
        text = (PANEL / name).read_text(encoding="utf-8")
        assert not re.search(r"<style|\sstyle=|\son\w+=\"|data:audio|;base64,", text), name


def test_groks_one_limit_is_read_from_its_answer() -> None:
    said = {"status": "ok", "plan": "Pro", "period": "monthly", "usedPercent": 4.343434343434343,
            "resetsAt": "2026-12-30T21:20:22Z", "payAsYouGo": {"mode": "disabled"}}
    resets = datetime(2026, 12, 30, 21, 20, 22, tzinfo=timezone.utc).timestamp() * 1000
    assert from_grok(said) == [{"name": "Month", "used": 4, "resets": resets}]
    assert from_grok({**said, "period": "weekly", "resetsAt": None}) == [
        {"name": "Week", "used": 4, "resets": None}]
    assert from_grok({**said, "usedPercent": None}) == [
        {"name": "Month", "used": None, "resets": None}]
    assert from_grok({**said, "period": "daily"}) == []  # the panel has no bar for it
    assert from_grok({**said, "status": "error"}) == []


def test_geminis_limits_are_read_from_what_is_left() -> None:
    weekly = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.979,
              "reset_time": "2027-01-02T20:29:32Z"}
    others = {"name": "Claude and GPT models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.5}]}

    def limits(*buckets: dict[str, Any]) -> list[dict[str, Any]]:
        return from_gemini({"groups": [{"name": "Gemini Models", "buckets": buckets}, others]})

    week = {"name": "Week", "used": 2,
            "resets": datetime(2027, 1, 2, 20, 29, 32, tzinfo=timezone.utc).timestamp() * 1000}
    assert limits(weekly, {"window": "5h", "remaining_fraction": 1}) == [
        {"name": "5 hours", "used": 0, "resets": None}, week]
    assert limits(weekly, {"window": "5h"}) == [
        {"name": "5 hours", "used": None, "resets": None}, week]
    assert limits(weekly) == [week]


def test_claude_codes_limits_are_read_from_its_words() -> None:
    said = ("Current session: 37% used · resets Dec 25, 4:20pm (America/Los_Angeles)\n"
            "Current week (all models): 80% used · resets Jan 2, 12am (America/Los_Angeles)")
    assert from_claude(said, datetime(2026, 12, 25, 13)) == [
        {"name": "5 hours", "used": 37,
         "resets": datetime(2026, 12, 25, 16, 20).timestamp() * 1000},
        {"name": "Week", "used": 80, "resets": datetime(2027, 1, 2).timestamp() * 1000}]
    assert from_claude("Current session: 0% used", datetime.now()) == [
        {"name": "5 hours", "used": 0, "resets": None}]
    assert from_claude("You have used some of it", datetime.now()) == []


def test_claude_codes_limits_can_say_the_day_and_the_year() -> None:
    now = datetime(2026, 12, 25, 21)
    said = ("Current week (all models): 3% used · day 1 of 7 · resets Jan 1, 2027, 12pm "
            "(America/Los_Angeles)\n"
            "Current week (Fable): 1% used · resets Jan 1, 2027, 12pm (America/Los_Angeles)")
    assert from_claude(said, now) == [
        {"name": "Week", "used": 3, "resets": datetime(2027, 1, 1, 12).timestamp() * 1000}]
    assert from_claude("Current session: 9% used · resets Dec 26, 2026, 1:30am", now) == [
        {"name": "5 hours", "used": 9, "resets": datetime(2026, 12, 26, 1, 30).timestamp() * 1000}]
    assert from_claude("Current week (all models): 3% used · day 1 of 7", now) == [
        {"name": "Week", "used": 3, "resets": None}]


def test_a_limit_that_cant_be_read_is_not_taken_for_one_the_account_lacks() -> None:
    now = datetime(2026, 12, 25, 21)
    session, week = "Current session: 37% used", "Current week (all models): 3% used"
    five = {"name": "5 hours", "used": 37, "resets": None}
    unread = [{"name": name, "used": None, "resets": None} for name in ("5 hours", "Week")]
    assert from_claude(session, now) == [five]  # it has no weekly limit
    assert from_claude(f"{session}\nCurrent week (all models): a little", now) == [five, unread[1]]
    assert from_claude(f"Current session is new\n{week}", now) == [
        unread[0], {"name": "Week", "used": 3, "resets": None}]

    known = {"usedPercent": 37, "windowDurationMins": 300}
    other = {"usedPercent": 90, "windowDurationMins": 20160}
    assert from_codex({"primary": known, "secondary": None}) == [five]
    assert from_codex({"primary": known, "secondary": other}) == [five, unread[1]]
    assert from_codex({"primary": other, "secondary": None}) == unread  # it could be either


def test_codexs_limits_are_read_from_its_answer() -> None:
    assert from_codex({
        "primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 1000},
        "secondary": {"usedPercent": 13, "windowDurationMins": 10080, "resetsAt": None},
    }) == [{"name": "5 hours", "used": 12, "resets": 1_000_000},
           {"name": "Week", "used": 13, "resets": None}]
    assert from_codex({"primary": None}) == []


def test_limits_are_asked_for_once_and_never_guessed() -> None:
    asked: list[str] = []

    def works() -> list[dict[str, Any]]:
        asked.append("works")
        return [{"name": "Week", "used": 5, "resets": None}]

    def breaks() -> list[dict[str, Any]]:
        asked.append("breaks")
        raise KeyError("result")

    limits = Limits({"ClaudeCode": works, "Codex": breaks})
    for _ in range(2):
        assert limits.of("ClaudeCode")["limits"][0]["used"] == 5
        assert limits.of("Codex") == limits.of("Else") == {"limits": []}
    assert asked == ["works", "breaks"]


# The command

def _ui(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main(["ui", *argv], environ={}, stdout=out), out.getvalue()


@pytest.mark.parametrize("argv, why", [
    (["--store=azure"], "--store sqlite"),
    (["--parameter=colour=red"], "unknown parameter(s): colour"),
    (["--run-id=nope"], "no run 'nope'"),
    (["--log-folder=nope"], "there is no folder nope"),
    (["--run-id=7", "--parameter=value=on"], "keeps the parameters it began with"),
])
def test_what_the_command_refuses(
    argv: list[str], why: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    code, text = _ui("--runbook=samples.cli.hello:runbook", *argv)
    assert code == EXIT_USAGE and why in text
    assert not list(tmp_path.iterdir())


def test_a_runbook_that_lists_no_parameters_shows_the_ones_given(open_panel: Open) -> None:
    about = open_panel("--parameter=who=me", name="silent").about()
    assert not about["lists_parameters"]
    assert [(field["name"], field["value"]) for field in about["fields"]] == [("who", "me")]


def test_a_choice_is_shown_as_it_is_and_starts_with_the_last_one_used(
    open_panel: Open, tmp_path: Path,
) -> None:
    common = ("--resource=demo", f"--sqlite-path={tmp_path / 's.db'}")
    driver = open_panel(*common, name="picks")
    [models] = driver.about()["fields"]
    assert models["value"] == "One"
    first = models["choices"][0]
    assert (first["value"], first["name"], first["description"]) == (
        "One", "The first", "It is quick")
    assert not any(first["details"].values())  # it gave none
    driver.start({"models": "Two"}, "demo")
    _wait(driver, "succeeded")
    assert driver.about()["fields"][0]["value"] == "Two"
    assert open_panel(*common, name="picks").about()["fields"][0]["value"] == "Two"
    # What was asked for comes first.
    asked = open_panel(*common, "--models=One", name="picks")
    assert asked.about()["fields"][0]["value"] == "One"


def test_a_port_in_use_is_a_bad_request(server: PanelServer) -> None:
    code, text = _ui("--runbook=samples.cli.hello:runbook", "--no-browser",
                     f"--port={server.server_port}")
    assert code == EXIT_USAGE and "could not start" in text
    assert f"port {server.server_port} is taken" in text


def _closed_at_once(monkeypatch: pytest.MonkeyPatch, *argv: str) -> tuple[int, str]:
    """Open the panel for real, and press Ctrl+C straight away."""
    def ctrl_c(server: PanelServer) -> None:
        raise KeyboardInterrupt
    monkeypatch.setattr(PanelServer, "serve_forever", ctrl_c)
    code, text = _ui("--runbook=samples.cli.hello:runbook", "--no-browser", *argv)
    [port] = re.findall(r"The panel is at http://127\.0\.0\.1:(\d+)/#", text)
    assert code == 0
    return int(port), text


def _free_port() -> int:
    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        return int(one.getsockname()[1])


def test_the_panel_has_a_usual_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli._PANEL_PORT == 32187
    usual = _free_port()  # the real one may be in use here
    monkeypatch.setattr(cli, "_PANEL_PORT", usual)
    port, text = _closed_at_once(monkeypatch)
    assert port == usual and "is taken" not in text
    assert _closed_at_once(monkeypatch, "--port=0")[0] != usual


def test_any_free_port_does_if_the_usual_one_is_taken(
    server: PanelServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_PANEL_PORT", server.server_port)
    port, text = _closed_at_once(monkeypatch)
    assert port != server.server_port
    assert f"Port {server.server_port} is taken, so the panel is using port {port}" in text


def test_nothing_else_can_share_the_panels_port(server: PanelServer) -> None:
    with pytest.raises(OSError):
        PanelServer(server.board, server.server_port)
    with socket.socket() as other:
        if sys.platform == "win32":  # where this is how a program asks to share
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            other.bind(("127.0.0.1", server.server_port))


# The web server

@pytest.fixture
def server(tmp_path: Path) -> Iterator[PanelServer]:
    with PanelServer(Board(_with_status(tmp_path, outcome="failed"))) as running:
        thread = threading.Thread(target=running.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield running
        running.shutdown()
        thread.join()


def _ask(
    server: PanelServer, method: str, path: str, body: object = None, **headers: str,
) -> tuple[int, bytes]:
    sent = {"X-Astromech-Key": server.key, **{k.replace("_", "-"): v for k, v in headers.items()}}
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        connection.request(method, path, headers=sent,
                           body=None if body is None else json.dumps(body))
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


def test_the_page_is_served_without_the_key_but_nothing_else_is(server: PanelServer) -> None:
    for path in ("/", "/page.css", "/page.js", "/hologram.js", "/bay.css", "/bay.js", "/spider.js",
                 "/droidhold.css", "/droidhold.js", "/droidhologram.js", "/droidmachine.js"):
        status, body = _ask(server, "GET", path, X_Astromech_Key="")
        assert status == 200 and server.key.encode() not in body
    css = _ask(server, "GET", "/page.css")[1].decode()
    pictures = set(re.findall(r"url\((parts/[^)]+)\)", css))
    assert len(pictures) > 20
    for picture in pictures:
        status, body = _ask(server, "GET", f"/{picture}", X_Astromech_Key="")
        assert status == 200 and body[8:12] == b"WEBP"
    for key in ("", "wrong", server.key + "x", "caf\u00e9"):
        for path in ("/about", "/now", "/picture", "/image?id=1", "/checks?ask=1",
                     "/models?of=Codex", "/connection?of=Qwen"):
            assert _ask(server, "GET", path, X_Astromech_Key=key)[0] == 403
        assert _ask(server, "POST", "/new", {"run_id": "7"}, X_Astromech_Key=key)[0] == 403
    assert json.loads(_ask(server, "GET", "/now")[1])["run_id"] == "7"
    assert json.loads(_ask(server, "GET", "/models?of=Codex")[1]) == {"models": []}
    assert server.server_address[0] == "127.0.0.1"


_APP_FILES = {
    "app.webmanifest": "application/manifest+json",
    "worker.js": "text/javascript; charset=utf-8",
    "splash.js": "text/javascript; charset=utf-8",
    "away.html": "text/html; charset=utf-8",
    "away.css": "text/css; charset=utf-8",
    "away.js": "text/javascript; charset=utf-8",
}


@pytest.mark.parametrize("name", _APP_FILES)
def test_each_file_of_the_app_is_served_without_the_key_and_packaged(
    server: PanelServer, name: str,
) -> None:
    with urlopen(f"{server.url}{name}", timeout=10) as answer:
        body = answer.read()
        headers = answer.headers
    assert body == (PANEL / name).read_bytes() and server.key.encode() not in body
    assert headers["Content-Type"] == _APP_FILES[name]
    assert headers["Cache-Control"] == "no-store"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Content-Security-Policy"] == (
        "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
    project = tomllib.loads((PANEL.parents[2] / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = project["tool"]["setuptools"]["package-data"]["astromech.panel"]
    assert PANEL / name in {file for pattern in patterns for file in PANEL.glob(pattern)}


def test_the_manifest_makes_an_app_of_the_panel_and_has_no_key(server: PanelServer) -> None:
    body = _ask(server, "GET", "/app.webmanifest", X_Astromech_Key="")[1].decode()
    manifest = json.loads(body)
    assert (manifest["name"], manifest["display"], manifest["start_url"]) == (
        "Astromech", "standalone", "/")
    assert server.key not in body and "#" not in body and "?" not in body
    icons = {icon["src"]: (icon["sizes"], icon.get("purpose")) for icon in manifest["icons"]}
    sizes = (16, 24, 32, 48, 64, 128, 192, 256, 512)
    assert icons == {
        **{f"parts/app-icon-{size}.png": (f"{size}x{size}", None) for size in sizes},
        **{f"parts/app-icon-maskable-{size}.png": (f"{size}x{size}", "maskable")
           for size in (192, 512)},
    }
    page = _ask(server, "GET", "/")[1].decode()
    assert '<link rel="manifest" href="app.webmanifest">' in page


def test_each_part_is_served_as_what_it_is(server: PanelServer) -> None:
    kinds = {"webp": "image/webp", "png": "image/png", "mp3": "audio/mpeg", "wav": "audio/wav",
             "css": "text/css; charset=utf-8", "js": "text/javascript; charset=utf-8"}
    parts = [f"parts/{name}" for name in _parts_the_page_names()]
    assert sum(name.endswith((".mp3", ".wav")) for name in parts) == 9
    for name in [*parts, "bay.css", "bay.js", "droidhold.css", "droidhold.js", "droidhologram.js", "droidmachine.js"]:
        with urlopen(f"{server.url}{name}", timeout=10) as answer:
            assert answer.headers["Content-Type"] == kinds[name.rpartition(".")[2]]
            assert answer.read() == (PANEL / name).read_bytes()


def test_an_open_panel_keeps_the_page_it_started_with_through_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = shutil.copytree(PANEL, tmp_path / "panel", ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    monkeypatch.setattr("astromech.panel.server._HERE", files)
    names = ("page.html", "page.js", "parts/plate.webp")
    started = {name: (files / name).read_bytes() for name in names}
    with PanelServer(Board(_with_status(tmp_path, outcome="failed"))) as running:
        thread = threading.Thread(target=running.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            (files / "page.html").write_text('<script src="new.js"></script>', encoding="utf-8")
            (files / "page.js").write_text("New.start();", encoding="utf-8")
            (files / "parts" / "plate.webp").unlink()
            for name in names:
                path = "/" if name == "page.html" else f"/{name}"
                assert _ask(running, "GET", path) == (200, started[name])
        finally:
            running.shutdown()
            thread.join()


def test_the_small_monitor_opens_the_page_in_a_new_tab(server: PanelServer) -> None:
    page = _ask(server, "GET", "/")[1].decode()
    [address] = re.findall(r'<a\s[^>]*id="open-page"[^>]*>', page)
    assert 'target="_blank"' in address and 'rel="noopener noreferrer"' in address


def test_other_websites_cannot_press_a_button(server: PanelServer) -> None:
    port = server.server_port
    press = {"run_id": "7"}
    assert _ask(server, "POST", "/new", press, Origin="https://evil.example")[0] == 403
    assert _ask(server, "POST", "/new", press, Origin="null")[0] == 403
    assert _ask(server, "POST", "/new", press, Host=f"evil.example:{port}")[0] == 403
    assert _ask(server, "OPTIONS", "/new", Origin="https://evil.example")[0] == 501
    assert server.board.driver.now()["run_id"] == "7"
    assert _ask(server, "POST", "/new", press, Origin=f"http://127.0.0.1:{port}")[0] == 200
    assert server.board.driver.now()["run_id"] is None


def test_the_page_can_keep_a_droids_picks(
    server: PanelServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept: list[tuple[str, str]] = []
    monkeypatch.setattr(server.board, "keep_crew", lambda droid, crew: kept.append((droid, crew)))
    assert _ask(server, "POST", "/keep-crew", {"droid": "Codex", "crew": "coder=sol:low"})[0] == 200
    assert kept == [("Codex", "coder=sol:low")]


def test_the_page_can_show_and_change_a_connection(
    server: PanelServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pressed: list[tuple[Any, ...]] = []
    for name in ("connection", "connect", "choose_model"):
        monkeypatch.setattr(server.board, name, lambda *given, name=name: pressed.append(
            (name, *given)))
    assert _ask(server, "GET", "/connection?of=Qwen")[0] == 200
    assert _ask(server, "POST", "/connect", {"droid": "Qwen", "given": {"key": "k"}})[0] == 200
    assert _ask(server, "POST", "/choose-model", {"droid": "Qwen", "model": "m"})[0] == 200
    assert pressed == [("connection", "Qwen"), ("connect", "Qwen", {"key": "k"}),
                       ("choose_model", "Qwen", "m")]


@pytest.mark.parametrize("path, body", [
    ("/start", {"page": 0, "parameters": {"who": 1}, "resource": "demo"}),
    ("/start", {"page": 0, "parameters": ["who"], "resource": "demo"}),
    ("/start", {"page": 0, "parameters": {}}),
    ("/approve", {"run_id": "7"}),
    ("/approve", {"run_id": "7", "stage": "change", "read": 1}),
    ("/start", {"parameters": {}, "resource": "demo"}),
    ("/choose", {"page": 0, "at": "1"}),
    ("/environment", {"page": 0}),
    ("/pick", {"name": 1}),
    ("/use-group", {"page": 0, "id": 1, "used": True, "runbook": None}),
    ("/keep-crew", {"droid": "Nobody", "crew": ""}),
    ("/keep-crew", {"droid": "Codex", "crew": 1}),
    ("/connect", {"droid": "Qwen"}),
    ("/connect", {"droid": "Qwen", "given": ["x"]}),
    ("/connect", {"droid": "Qwen", "given": {"key": 1}}),
    ("/connect", {"droid": 7, "given": {}}),
    ("/choose-model", {"droid": "Qwen", "model": 1}),
    ("/save-group", {"version": 0, "name": "a", "id": None, "variables": [["Repo"]]}),
    ("/save-group", {"version": 0, "name": "a", "id": None, "variables": {"Repo": "x"}}),
    ("/save-group", {"version": 0, "name": "a", "id": True, "variables": []}),
    ("/save-group", {"version": 0, "name": 1, "id": None, "variables": []}),
    ("/save-group", {"version": 0, "name": "a", "id": None, "variables": [], "image": "x"}),
    ("/save-group", {"version": 0, "name": "a", "id": None, "variables": [],
                     "image": {"copy": True}}),
    ("/save-group", {"version": 0, "name": "a", "id": None, "variables": [],
                     "image": {"data": 1}}),
    ("/save-group", {"version": 0, "name": "a", "id": None, "variables": [],
                     "use": {"set": "a", "used": "yes", "runbook": None}}),
    ("/delete-group", {"id": 1}),
    ("/delete-group", {"version": 0, "id": True}),
    ("/delete-group", {"version": 0, "id": "1"}),
    ("/new", {"run_id": 7}),
    ("/new", ["7"]),
    ("/reopen", {"run_id": "7"}),
    ("/new", None),
])
def test_only_what_the_page_sends_is_understood(
    server: PanelServer, path: str, body: object,
) -> None:
    assert _ask(server, "POST", path, body)[0] == 400
    assert server.board.driver.now()["run_id"] == "7"


def test_a_refused_press_says_why(server: PanelServer) -> None:
    status, body = _ask(server, "POST", "/approve", {"run_id": "7", "stage": "change"})
    assert status == 409 and "moved on" in json.loads(body)["message"]


@pytest.mark.parametrize("path", ["/driver.py", "/../cli.py", "/page.html"])
def test_no_other_file_is_served(server: PanelServer, path: str) -> None:
    assert _ask(server, "GET", path)[0] == 404


@pytest.mark.parametrize("query", ["", "?id=", "?id=x", "?id=-1", "?id=1.5"])
def test_an_image_is_asked_for_by_a_whole_number(server: PanelServer, query: str) -> None:
    assert _ask(server, "GET", f"/image{query}")[0] == 400


@pytest.mark.parametrize("position", ["-1,0", "x", "5", "1,2,3", "9" * 20 + ",0"])
def test_a_bad_position_is_refused(server: PanelServer, position: str) -> None:
    assert _ask(server, "GET", f"/now?from={position}")[0] == 400
