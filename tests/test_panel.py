"""The panel: real runs of a small runbook, driven the way the page drives them."""

from __future__ import annotations

import io
import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest

import astromech
from astromech.audit import StoredAuditRecord
from astromech.cli import EXIT_USAGE, main
from astromech.panel import Board, Driver, Field, PanelServer, Refused
from astromech.panel.driver import Commands
from astromech.panel.times import Times, past_times, read_times
from astromech.runner import _LATE

# Its stages leave files behind, because every run is a program of its own.
RUNBOOK = '''
import time
from pathlib import Path
from astromech.models import Parameter, Reversibility, Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import Runbook

class Step:
    def __init__(self, name): self.name = name
    def observe(self, ctx): return "yes" if Path(self.name).exists() else "no"
    def desired(self, ctx): return "yes"
    def act(self, ctx):
        if Path("slow").exists(): time.sleep(2)
        if Path("crash").exists(): raise RuntimeError("the network went away")
        if Path("fail").exists(): raise PreIssuanceFailure("it said no")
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

    def open_it(*argv: str, name: str = "runbook") -> Driver:
        out = io.StringIO()
        code = main(["ui", f"--runbook={module}:{name}", *argv], environ={}, stdout=out)
        assert code == 0, out.getvalue()
        return opened[-1]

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
    (tmp_path / "slow").touch()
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
    assert _wait(second, "waiting")["parameters"]["who"] == "me"
    assert "look done" in _log(second)


def test_a_failed_run_can_carry_on(open_panel: Open, tmp_path: Path) -> None:
    (tmp_path / "fail").touch()
    driver = open_panel()
    driver.start({"who": "me"}, "demo")
    failed = _wait(driver, "failed")
    assert "it said no" in failed["message"]
    assert failed["buttons"] == ["carry-on", "new"]
    (tmp_path / "fail").unlink()
    driver.carry_on(failed["run_id"])
    assert _wait(driver, "waiting")["run_id"] == failed["run_id"]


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


def test_a_stage_that_can_be_undone_is_done_again_after_a_crash(
    open_panel: Open, tmp_path: Path,
) -> None:
    driver = open_panel()
    (tmp_path / "crash").touch()
    driver.start({"who": "me"}, "demo")
    crashed = _wait(driver, "unknown")
    assert (crashed["stage"], crashed["buttons"], crashed["command"]) == (
        "look", ["carry-on", "new"], None)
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
    (tmp_path / "slow").touch()
    driver.start({}, "demo")
    run_id = _wait_for(driver, "pause")
    driver.pause(run_id)
    driver.keep_going(_wait_for(driver, "keep-going"))
    driver.pause(_wait_for(driver, "pause"))

    paused = _wait(driver, "paused")
    assert (paused["stage"], paused["buttons"]) == ("change", ["carry-on", "new"])
    assert [stage["state"] for stage in paused["stages"]] == ["completed", "not-started"]
    assert "asked for a pause" in paused["message"]
    assert open_panel(f"--run-id={run_id}", name="free").now()["state"] == "paused"

    driver.carry_on(run_id)
    last = _wait_for_stage(driver, "change")
    assert last["buttons"] == []  # nothing comes after it
    assert _wait(driver, "succeeded")["message"] is None


def _wait_for_stage(driver: Driver, stage: str) -> dict[str, Any]:
    until = time.monotonic() + 60
    while (now := driver.now())["since"] is None or now["stages"][-1]["state"] != "in-progress":
        assert now["stage"] == stage and time.monotonic() < until, f"still {now}"
        time.sleep(0.05)
    return now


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
    assert times == Times(worked=8, stages={"a": 4, "b": 2})


def test_a_stretch_that_was_cut_off_ends_at_its_last_record() -> None:
    cut_off = [(0, "run-started"), (2, "stage-completed", "a"), (3, "stage-intent-recorded", "b")]
    assert read_times(_trail(*cut_off), going=False).worked == 3
    again = _trail(*cut_off, (900, "run-started"), (904, "stage-completed", "b"))
    times = read_times(again, going=True)
    assert (times.worked, times.stages) == (3, {"a": 2, "b": 4})
    assert times.since is not None and times.stage_since is not None
    assert (times.stage_since - times.since).total_seconds() == 4


def test_times_that_would_mislead_are_left_out() -> None:
    rows = _trail(
        (0, "run-started"), (9, "stage-still-running", "a"), (9, "run-paused", "a"),
        (60, "run-started"), (61, "stage-completed", "a"), (62, "stage-completed", "b"))
    late = {**rows[-1].payload, "after_state": _LATE}
    rows[-1] = StoredAuditRecord(late, "", "")
    rows.append(StoredAuditRecord({"unreadable": True}, "", ""))
    assert read_times(rows, going=False).stages == {}


def test_a_stage_is_compared_with_the_last_three_runs_that_finished_it() -> None:
    newest_first = [Times(stages={"a": 1}), Times(), Times(stages={"a": 2, "b": 7}),
                    Times(stages={"a": 3}), Times(stages={"a": 4})]
    assert past_times(newest_first) == {"a": [3, 2, 1], "b": [7]}


def test_the_page_gets_times_from_real_runs(open_panel: Open, tmp_path: Path) -> None:
    driver = open_panel()
    ready = driver.now()
    assert (ready["worked"], ready["since"], ready["stages"][0]["past"]) == (0, None, [])
    (tmp_path / "slow").touch()
    driver.start({"who": "me"}, "demo")
    until = time.monotonic() + 60
    while (going := driver.now())["since"] is None:
        assert time.monotonic() < until
        time.sleep(0.05)
    assert going["state"] == "running" and going["stage_since"] >= going["since"]
    waiting = _wait(driver, "waiting")
    assert waiting["since"] is None and waiting["worked"] >= 2
    assert waiting["stages"][0]["seconds"] >= 2 and waiting["stages"][1]["seconds"] is None
    assert waiting["stages"][0]["past"] == []  # not compared with itself
    driver.new(waiting["run_id"])
    assert driver.now()["stages"][0]["past"] == [waiting["stages"][0]["seconds"]]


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


def test_a_port_in_use_is_a_bad_request(server: PanelServer) -> None:
    code, text = _ui("--runbook=samples.cli.hello:runbook", "--no-browser",
                     f"--port={server.server_port}")
    assert code == EXIT_USAGE and "could not start" in text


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
    for path in ("/", "/page.css", "/page.js", "/hologram.js"):
        status, body = _ask(server, "GET", path, X_Astromech_Key="")
        assert status == 200 and server.key.encode() not in body
    css = _ask(server, "GET", "/page.css")[1].decode()
    pictures = set(re.findall(r"url\((parts/[^)]+)\)", css))
    assert len(pictures) > 20
    for picture in pictures:
        status, body = _ask(server, "GET", f"/{picture}", X_Astromech_Key="")
        assert status == 200 and body[8:12] == b"WEBP"
    for key in ("", "wrong", server.key + "x", "caf\u00e9"):
        for path in ("/about", "/now", "/picture", "/image?id=1"):
            assert _ask(server, "GET", path, X_Astromech_Key=key)[0] == 403
        assert _ask(server, "POST", "/new", {"run_id": "7"}, X_Astromech_Key=key)[0] == 403
    assert json.loads(_ask(server, "GET", "/now")[1])["run_id"] == "7"
    assert server.server_address[0] == "127.0.0.1"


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
