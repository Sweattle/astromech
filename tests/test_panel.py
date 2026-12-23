"""The panel: real runs of a small runbook, driven the way the page drives them."""

from __future__ import annotations

import io
import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest

import astromech
from astromech.cli import EXIT_USAGE, main
from astromech.panel import Driver, Field, PanelServer, Refused
from astromech.panel.driver import Commands

# Its stages leave files behind, because every run is a program of its own.
RUNBOOK = '''
import time
from pathlib import Path
from astromech.models import Input, Reversibility, Stage
from astromech.operations import PreIssuanceFailure
from astromech.runner import Runbook

class Step:
    def __init__(self, name): self.name = name
    def observe(self, ctx): return "yes" if Path(self.name).exists() else "no"
    def desired(self, ctx): return "yes"
    def act(self, ctx):
        if Path("slow").exists(): time.sleep(2)
        if Path("fail").exists(): raise PreIssuanceFailure("it said no")
        Path(self.name).write_text(ctx.inputs.get("who", "nobody"), encoding="utf-8")

STAGES = [(Stage("look"), Step("looked")),
          (Stage("change", Reversibility.IRREVERSIBLE, gated=True), Step("changed"))]
runbook = Runbook("demo", STAGES, inputs=[
    Input("who", "Who it is for.", required=True), Input("size", "How big.", default="small")])
silent = Runbook("silent", STAGES)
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
    monkeypatch.setattr("astromech.panel.serve", lambda driver, *_: opened.append(driver))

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
    assert waiting["inputs"] == {"who": "Zo\u00eb \u4e2d", "size": "small"}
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
    driver = open_panel("--input=who=me", "--resource=demo")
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
    assert (now["state"], now["buttons"]) == ("running", [])
    assert _wait(second, "waiting")["inputs"]["who"] == "me"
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

def test_a_missing_input_gives_the_boxes_back(open_panel: Open) -> None:
    driver = open_panel()
    driver.start({"who": ""}, "demo")
    until = time.monotonic() + 60
    while driver.now()["state"] != "ready":
        assert time.monotonic() < until
        time.sleep(0.05)
    now = driver.now()
    assert "missing required input(s): who" in now["message"]
    assert (now["run_id"], now["buttons"]) == (None, ["start"])


def test_the_boxes_are_checked(open_panel: Open) -> None:
    driver = open_panel()
    with pytest.raises(Refused, match="acts on"):
        driver.start({"who": "me"}, "  ")
    with pytest.raises(Refused, match="no input called colour"):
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
              "run": {"inputs": {}}, "runbook_version": {"state": "ok"}, **status}
    return Driver(
        runbook_id="demo", version="1", stages=[stage], fields=[Field("who")],
        lists_inputs=True, resource="", user="me", folder=tmp_path, run_id="7",
        commands=Commands([], [], {}, lambda *words: " ".join(words)),
        read_status=lambda run_id: answer)


def test_nobody_can_carry_on_from_the_page_when_the_outcome_is_unknown(tmp_path: Path) -> None:
    driver = _with_status(tmp_path, outcome="indeterminate")
    now = driver.now()
    assert (now["state"], now["buttons"], now["command"]) == ("unknown", ["new"], "status 7")
    with pytest.raises(Refused):
        driver.carry_on("7")
    # A stage that can be undone is safe to try again, so that command is shown.
    undoable = {"id": "change", "approved_by": None, "reversibility": "reversible"}
    now = _with_status(tmp_path, outcome="indeterminate", stages=[undoable],
                       run={"inputs": {"who": "me"}}).now()
    assert now["command"] == "run 7 --resource=demo --input=who=me"
    assert now["buttons"] == ["new"]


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


# The command

def _ui(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main(["ui", *argv], environ={}, stdout=out), out.getvalue()


@pytest.mark.parametrize("argv, why", [
    (["--store=azure"], "--store sqlite"),
    (["--input=colour=red"], "unknown input(s): colour"),
    (["--run-id=nope"], "no run 'nope'"),
    (["--log-folder=nope"], "there is no folder nope"),
    (["--run-id=7", "--input=value=on"], "keeps the inputs it began with"),
])
def test_what_the_command_refuses(
    argv: list[str], why: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    code, text = _ui("--runbook=samples.cli.hello:runbook", *argv)
    assert code == EXIT_USAGE and why in text
    assert not list(tmp_path.iterdir())


def test_a_runbook_that_lists_no_inputs_shows_the_ones_given(open_panel: Open) -> None:
    about = open_panel("--input=who=me", name="silent").about()
    assert not about["lists_inputs"]
    assert [(field["name"], field["value"]) for field in about["fields"]] == [("who", "me")]


def test_a_port_in_use_is_a_bad_request(server: PanelServer) -> None:
    code, text = _ui("--runbook=samples.cli.hello:runbook", "--no-browser",
                     f"--port={server.server_port}")
    assert code == EXIT_USAGE and "could not start" in text


# The web server

@pytest.fixture
def server(tmp_path: Path) -> Iterator[PanelServer]:
    with PanelServer(_with_status(tmp_path, outcome="failed")) as running:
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
    for path in ("/", "/page.css", "/page.js"):
        status, body = _ask(server, "GET", path, X_Astromech_Key="")
        assert status == 200 and server.key.encode() not in body
    css = _ask(server, "GET", "/page.css")[1].decode()
    pictures = set(re.findall(r"url\((parts/[^)]+)\)", css))
    assert len(pictures) > 20
    for picture in pictures:
        status, body = _ask(server, "GET", f"/{picture}", X_Astromech_Key="")
        assert status == 200 and body[8:12] == b"WEBP"
    for key in ("", "wrong", server.key + "x", "caf\u00e9"):
        for path in ("/about", "/now"):
            assert _ask(server, "GET", path, X_Astromech_Key=key)[0] == 403
        assert _ask(server, "POST", "/new", {"run_id": "7"}, X_Astromech_Key=key)[0] == 403
    assert json.loads(_ask(server, "GET", "/now")[1])["run_id"] == "7"
    assert server.server_address[0] == "127.0.0.1"


def test_other_websites_cannot_press_a_button(server: PanelServer) -> None:
    port = server.server_port
    press = {"run_id": "7"}
    assert _ask(server, "POST", "/new", press, Origin="https://evil.example")[0] == 403
    assert _ask(server, "POST", "/new", press, Origin="null")[0] == 403
    assert _ask(server, "POST", "/new", press, Host=f"evil.example:{port}")[0] == 403
    assert _ask(server, "OPTIONS", "/new", Origin="https://evil.example")[0] == 501
    assert server.driver.now()["run_id"] == "7"
    assert _ask(server, "POST", "/new", press, Origin=f"http://127.0.0.1:{port}")[0] == 200
    assert server.driver.now()["run_id"] is None


@pytest.mark.parametrize("path, body", [
    ("/start", {"inputs": {"who": 1}, "resource": "demo"}),
    ("/start", {"inputs": ["who"], "resource": "demo"}),
    ("/start", {"inputs": {}}),
    ("/approve", {"run_id": "7"}),
    ("/new", {"run_id": 7}),
    ("/new", ["7"]),
    ("/reopen", {"run_id": "7"}),
    ("/new", None),
])
def test_only_what_the_page_sends_is_understood(
    server: PanelServer, path: str, body: object,
) -> None:
    assert _ask(server, "POST", path, body)[0] == 400
    assert server.driver.now()["run_id"] == "7"


def test_a_refused_press_says_why(server: PanelServer) -> None:
    status, body = _ask(server, "POST", "/approve", {"run_id": "7", "stage": "change"})
    assert status == 409 and "moved on" in json.loads(body)["message"]


@pytest.mark.parametrize("path", ["/driver.py", "/../cli.py", "/page.html"])
def test_no_other_file_is_served(server: PanelServer, path: str) -> None:
    assert _ask(server, "GET", path)[0] == 404


@pytest.mark.parametrize("position", ["-1,0", "x", "5", "1,2,3", "9" * 20 + ",0"])
def test_a_bad_position_is_refused(server: PanelServer, position: str) -> None:
    assert _ask(server, "GET", f"/now?from={position}")[0] == 400
