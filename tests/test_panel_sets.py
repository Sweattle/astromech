"""Runbook sets in the panel: loading one, its variables, and picking."""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import astromech
from astromech.cli import EXIT_USAGE, main
from astromech.panel import Board, Driver, Refused, SetError, picture
from astromech.panel.driver import Commands
from astromech.panel.sets import list_sets, load_set

RUNBOOK = '''
from pathlib import Path
from astromech.models import Choice, CrewRole, Parameter, Stage
from astromech.runner import Runbook, StageOutput

class Step:
    def __init__(self, name): self.name = name
    def observe(self, ctx): return "yes" if Path(self.name).exists() else "no"
    def desired(self, ctx): return "yes"
    def act(self, ctx): Path(self.name).write_text(ctx.parameters["account"], encoding="utf-8")

PARAMETERS = [Parameter("account", "Which account.", required=True), Parameter("file", "A file.")]
check = Runbook("check", [(Stage("look"), Step("looked"))], parameters=PARAMETERS)
class Ask(Step):
    def act(self, ctx):
        super().act(ctx)
        ctx.record_output(StageOutput(
            digests=("first", "abc123"), text="https://example.com/pull/7"))

ask = Runbook("ask", [(Stage("look"), Step("looked")), (Stage("open"), Ask("opened"))],
              parameters=PARAMETERS)
class Idle(Step):
    def desired(self, ctx): return None
    def act(self, ctx): ctx.record_output(StageOutput(nothing_to_do=True))

askagain = Runbook("askagain", [
    (Stage("open"), Ask("opened")), (Stage("again"), Idle("never")),
    (Stage("merge", gated=True), Step("merged"))], parameters=PARAMETERS)
change = Runbook("change", [(Stage("swap", gated=True), Step("swapped"))], parameters=PARAMETERS)
plan = Runbook("plan", [(Stage("look"), Step("looked"))], parameters=[
    Parameter("models", "Which AI.", choices=(
        Choice("ClaudeCode"),
        Choice("Codex", crew=(CrewRole("coder", "Coder", "Codes", "sol", "high"),)))),
    Parameter("crew", "Its models.")])
'''

SET: dict[str, Any] = {
    "name": "Failover", "variables": {"Region": "west"}, "required": ["Account"],
    "environments": {"Test": {"Account": "test-db"}, "Prod": {"Account": "prod-db"}},
    "runbooks": [
        {"name": "Check", "runbook": "MODULE:check", "resource": "$(Account)",
         "parameters": {"account": "$(Account)-$(Region)"}, "browse": {"file": "plans"}},
        {"name": "Change", "runbook": "MODULE:change", "resource": "$(Account)",
         "parameters": {"account": "$(Account)"}, "variables": {"Account": "own-db"}},
    ],
}

Open = Callable[..., Board]


@pytest.fixture(autouse=True)
def pretend_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test starts a real browser."""
    monkeypatch.setattr(picture, "take_picture", lambda address: b"a picture")


@pytest.fixture(autouse=True)
def no_panel_is_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """There may be a real one on this computer."""
    monkeypatch.setattr("astromech.panel.icon.running", lambda *_: None)


def _write(folder: Path, file: str = "failover", **changes: Any) -> Path:
    path = folder / f"{file}.json"
    text = json.dumps({**SET, **changes}).replace("MODULE", f"set_demo_{folder.parent.name}")
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "sets").mkdir()
    return tmp_path / "sets"


@pytest.fixture
def open_panel(tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch) -> Open:
    (tmp_path / f"set_demo_{tmp_path.name}.py").write_text(RUNBOOK, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(astromech.__file__).parents[1]))
    opened: list[Board] = []
    monkeypatch.setattr("astromech.panel.serve", lambda board, *_: opened.append(board))

    def open_it(*argv: str) -> Board:
        code, text = _ui(*argv)
        assert code == 0, text
        return opened[-1]

    return open_it


def _ui(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main(["ui", *argv], environ={}, stdout=out), out.getvalue()


def _wait(board: Board, state: str) -> dict[str, Any]:
    until = time.monotonic() + 60
    while (now := board.now())["state"] != state:
        assert time.monotonic() < until, f"still {now}"
        time.sleep(0.05)
    return now


def _put_next_away(board: Board) -> None:
    """The next runbook has started by itself. Give its boxes back."""
    waiting = _wait(board, "waiting")
    board.driver.new(waiting["run_id"])


def _page(board: Board) -> int:
    return int(board.about()["page"])


# Reading a set

def test_the_closest_value_wins(folder: Path) -> None:
    loaded = load_set(_write(folder, variables={"Region": "west", "Account": "shared"}))
    check, change = loaded.books
    assert loaded.value(check, "$(Account)", None).text == "shared"
    test = loaded.value(check, "a/$(Account)/$(Region)", "Test")
    assert (test.text, test.note) == ("a/test-db/west", "From Test")
    everywhere = loaded.value(check, "$(Region)", "Test")  # nothing worth saying
    assert (everywhere.text, everywhere.note, everywhere.by_variable) == ("west", "", True)
    assert loaded.value(change, "$(Account)", "Prod").text == "own-db"


def test_a_variable_with_no_value_is_not_filled_in(folder: Path) -> None:
    loaded = load_set(_write(folder))
    unset = loaded.value(loaded.books[0], "$(Account)", None)
    assert (unset.text, unset.note) == (None, "Pick Test or Prod")
    assert loaded.value(loaded.books[0], "plain $5", None).text == "plain $5"


@pytest.mark.parametrize("changes, why", [
    ({"variables": {"Account": "test-db"}, "environments": {"Test": {"Account": "a"}, "Prod": {}}},
     r"Prod has no \$\(Account\)"),
    ({"environments": {"Test": {"Account": " "}}}, r"Test has no \$\(Account\)"),
    ({"environments": {}}, r"Failover has no \$\(Account\)"),
    ({"runbooks": [{"runbook": "a:b", "resource": "$(Gone.run)"}]}, "no runbook here has that name"),
    ({"runbooks": [{"runbook": "a:b", "resource": "$(Gone.fingerprint)"}]},
     "no runbook here has that name"),
    ({"variables": {"Region": 5}}, "text values"),
    ({"enviroments": {}}, "enviroments"),
    ({"runbooks": []}, "at least one"),
    ({"runbooks": [{"name": "x"}]}, "which \"runbook\""),
    ({"runbooks": [{"runbook": "a:b", "parameter": {}}]}, "\"parameter\""),
    ({"runbooks": [{"runbook": "a:b", "hide": ["x"]}]}, "hides x, but doesn't give it a value"),
    ({"runbooks": [{"runbook": "a:b", "show": {"part": "x"}}]}, "\"show\" takes a \"parameter\""),
    ({"runbooks": [{"runbook": "a:b", "show": {"parameter": "x"}}]}, "needs a \"browse\" folder"),
    ({"runbooks": [{"runbook": "a:b", "inputs": {}}]}, "\"inputs\" is now \"parameters\""),
    ({"runbooks": [{"runbook": "a:b", "tick": {"parameter": "x"}}]},
     "\"tick\" needs a \"parameter\""),
    ({"runbooks": [{"runbook": "a:b", "parameters": {"x": "1"},
                    "tick": {"parameter": "x", "label": "X", "value": "2"}}]},
     "nothing else can set it"),
    ({"runbooks": [{"runbook": "a:b", "hide": "x"}]}, "\"hide\" must be a list"),
    ({"runbooks": [{"runbook": "a:b", "resource": 5}]}, "\"resource\" must be text"),
    ({"runbooks": [{"runbook": "a:b", "resource": "$(a b)"}]}, "isn't a variable name"),
])
def test_a_set_with_something_wrong_does_not_load(
    folder: Path, changes: dict[str, Any], why: str,
) -> None:
    with pytest.raises(SetError, match=why):
        load_set(_write(folder, **changes))


@pytest.mark.parametrize("text", ["{", "[]", '{"name": "a", "name": "b"}'])
def test_a_file_that_is_not_a_set_says_so(folder: Path, text: str) -> None:
    (folder / "bad.json").write_text(text, encoding="utf-8")
    with pytest.raises(SetError, match="bad.json"):
        load_set(folder / "bad.json")
    assert list_sets(folder) == [{"pick": "bad.json", "name": "bad", "note": "can't be read"}]


def test_a_file_that_is_not_there_says_so(open_panel: Open, folder: Path) -> None:
    path = folder / "nope.json"
    with pytest.raises(SetError) as raised:
        load_set(path)
    message = str(raised.value)
    assert message == "There is no file nope.json."
    assert message.count("nope.json") == 1 and "Errno" not in message
    code, text = _ui(f"--set={path}")
    assert code == EXIT_USAGE and message in text


def test_a_folder_says_it_is_not_a_set(open_panel: Open, folder: Path) -> None:
    path = folder / "dir"
    path.mkdir()
    with pytest.raises(SetError) as raised:
        load_set(path)
    message = str(raised.value)
    assert message == "dir is a folder, not a runbook set."
    assert message.count("dir") == 1
    assert "Errno" not in message and "ermission" not in message
    code, text = _ui(f"--set={path}")
    assert code == EXIT_USAGE and message in text


# Using one

@pytest.mark.io
def test_picking_a_set_an_environment_and_running_it(open_panel: Open, folder: Path) -> None:
    board = open_panel_with_two(open_panel, folder)
    assert board.now()["state"] == "empty" and board.now()["buttons"] == []
    with pytest.raises(Refused, match="Pick a runbook set"):
        board.start(_page(board), {}, "")
    board.pick("failover.json")
    about = board.about()
    assert about["set"] == {"name": "Failover", "at": 0, "runbooks": ["Check", "Change"],
                            "environments": ["Test", "Prod"]}
    assert (about["fields"][0]["value"], about["resource"]) == ("", "")
    with pytest.raises(Refused, match="Pick Test or Prod first"):
        board.start(_page(board), {"account": "typed"}, "typed")

    board.use(_page(board), "Test")
    about = board.about()
    assert about["fields"][0]["value"] == "test-db-west" and about["resource"] == "test-db"
    board.start(about["page"], {"account": " ", "file": ""}, "")  # emptied boxes
    done = _wait(board, "succeeded")
    assert done["parameters"] == {"account": "test-db-west"} and done["resource"] == "test-db"
    assert (done["environment"], done["locked"], [one["state"] for one in done["boards"]]) == (
        "Test", True, ["succeeded", "ready"])
    with pytest.raises(Refused, match="has a run in Test"):
        board.use(_page(board), "Prod")

    _put_next_away(board)
    assert board.now()["state"] == "ready"
    board.start(_page(board), {"account": "typed", "file": ""}, "other")
    waiting = _wait(board, "waiting")
    assert waiting["parameters"] == {"account": "typed"}
    assert waiting["boards"][0]["state"] == "succeeded"
    board.choose(_page(board), 0)  # its run is still there
    assert board.now()["run_id"] == done["run_id"]
    board.pick("other.json")
    assert board.now()["environment"] is None and board.now()["run_id"] is None


def _with_run(folder: Path, **changes: Any) -> Path:
    check, change = SET["runbooks"]
    return _write(folder, runbooks=[
        check, {**change, "parameters": {**change["parameters"], "file": "out/$(Check.run).json"}},
    ], **changes)


@pytest.mark.io
def test_a_box_can_use_the_run_before_it(open_panel: Open, folder: Path) -> None:
    path = _with_run(folder, environments={}, variables={"Region": "west", "Account": "db"})
    board = open_panel(f"--set={path}")
    board.choose(_page(board), 1)
    box = board.about()["fields"][1]
    assert (box["value"], box["note"]) == ("", "Finish Check first")
    with pytest.raises(Refused, match="Finish Check first, or fill in the box"):
        board.start(_page(board), {"account": "", "file": ""}, "")

    board.choose(_page(board), 0)
    board.start(_page(board), {"account": "", "file": ""}, "")
    run = _wait(board, "succeeded")["run_id"]
    board.choose(_page(board), 1)
    box = board.about()["fields"][1]
    assert (box["value"], box["note"]) == (f"out/{run}.json", "From Check")

    again = open_panel(f"--set={path}")  # it is still the newest run
    again.choose(_page(again), 1)
    assert again.about()["fields"][1]["value"] == f"out/{run}.json"
    _wait(board, "waiting")


@pytest.mark.io
def test_a_reopened_panel_goes_on_from_where_the_set_was(open_panel: Open, folder: Path) -> None:
    path = _with_run(folder, environments={}, variables={"Region": "west", "Account": "db"})
    board = open_panel(f"--set={path}")
    board.start(_page(board), {"account": "", "file": ""}, "")
    _wait(board, "succeeded")
    waiting = _wait(board, "waiting")

    again = open_panel(f"--set={path}")
    now = again.now()
    assert again.about()["set"]["at"] == 1
    assert (now["run_id"], now["state"]) == (waiting["run_id"], "waiting")
    assert [one["state"] for one in now["boards"]] == ["succeeded", "waiting"]

    # A finished run is lit, and never starts the next runbook a second time.
    again.driver.new(waiting["run_id"])
    assert again.now()["state"] == again.now()["state"] == "ready"
    assert again.now()["boards"][0]["state"] == "succeeded"

    other = open_panel(f"--set={path}", "--resource=another")
    assert other.now()["run_id"] is None  # those runs were for something else

    board.driver.approve(waiting["run_id"], waiting["stage"], waiting["for_approval"])
    _wait(board, "succeeded")
    fresh = open_panel(f"--set={path}").now()  # it has been all the way round
    assert (fresh["run_id"], fresh["state"]) == (None, "ready")


@pytest.mark.io
def test_one_environment_never_uses_a_run_from_another(open_panel: Open, folder: Path) -> None:
    path = _with_run(folder)
    board = open_panel(f"--set={path}")
    board.use(_page(board), "Test")
    board.start(_page(board), {"account": "", "file": ""}, "")
    run = _wait(board, "succeeded")["run_id"]
    board.choose(_page(board), 1)
    assert board.about()["fields"][1]["value"] == f"out/{run}.json"
    _wait(board, "waiting")

    again = open_panel(f"--set={path}")
    again.use(_page(again), "Prod")
    again.choose(_page(again), 1)
    assert again.about()["fields"][1]["value"] == ""


def test_an_unfinished_run_is_not_passed_over_for_an_older_one() -> None:
    outcomes = {"new": "waiting-for-approval", "old": "succeeded"}
    driver = Driver(
        runbook_id="demo", version="1", stages=[], fields=[], lists_parameters=True, resource="",
        user="", folder=Path(), commands=Commands([], [], {}, lambda *words: ""),
        read_status=lambda run_id: {"outcome": outcomes[run_id]},
        recent_runs=lambda most: ["new", "old"][:most])
    assert driver.last_finished(earlier=True) is None
    outcomes["new"] = "succeeded"
    assert driver.last_finished(earlier=True) == "new"
    assert driver.last_finished(earlier=False) is None


@pytest.mark.io
def test_a_hidden_parameter_gets_no_box_but_is_still_used(open_panel: Open, folder: Path) -> None:
    check = {**SET["runbooks"][0], "hide": ["account", "file", "resource"],
             "parameters": {"account": "$(Account)", "file": "plain.txt"}}
    board = open_panel(f"--set={_write(folder, runbooks=[check])}")
    board.use(_page(board), "Test")
    assert board.about()["fields"] == [] and board.about()["resource_hidden"]
    with pytest.raises(Refused, match="The set decides account"):
        board.start(_page(board), {"account": "mine"}, "")
    board.start(_page(board), {}, "")
    done = _wait(board, "succeeded")
    assert done["parameters"] == {"account": "test-db", "file": "plain.txt"}
    assert done["resource"] == "test-db"


@pytest.mark.io
def test_a_hidden_parameter_that_has_no_value_yet_keeps_run_off(
    open_panel: Open, folder: Path,
) -> None:
    check, change = SET["runbooks"]
    change = {**change, "hide": ["file"],
              "parameters": {"account": "a", "file": "out/$(Check.run).json"}}
    path = _write(folder, runbooks=[check, change], environments={},
                  variables={"Region": "west", "Account": "db"})
    board = open_panel(f"--set={path}")
    board.choose(_page(board), 1)
    now = board.now()
    assert (now["needs"], now["buttons"]) == ("Finish Check first", [])
    assert now["hidden"] == {"file": "Finish Check first"}
    with pytest.raises(Refused, match="^Finish Check first.$"):
        board.start(_page(board), {"account": ""}, "")

    board.choose(_page(board), 0)
    board.start(_page(board), {"account": "", "file": ""}, "")
    run = _wait(board, "succeeded")["run_id"]
    _put_next_away(board)
    now = board.now()
    assert (now["needs"], now["buttons"]) == ("", ["start"])
    assert now["hidden"] == {"file": f"out/{run}.json"}
    board.start(_page(board), {"account": "a"}, "")
    now = _wait(board, "waiting")
    assert now["parameters"]["file"] == now["hidden"]["file"] == f"out/{run}.json"


@pytest.mark.io
def test_a_run_hands_its_fingerprint_to_the_next_runbook(open_panel: Open, folder: Path) -> None:
    check, change = SET["runbooks"]
    ask = {**check, "name": "Ask", "runbook": "MODULE:ask"}
    change = {**change, "hide": ["file"],
              "parameters": {"account": "a", "file": "$(Ask.fingerprint)"}}
    path = _write(folder, runbooks=[ask, change], environments={},
                  variables={"Region": "west", "Account": "db"})
    board = open_panel(f"--set={path}")
    board.choose(_page(board), 1)
    assert board.now()["needs"] == "Finish Ask first"
    board.choose(_page(board), 0)
    board.start(_page(board), {"account": "", "file": ""}, "")
    _wait(board, "succeeded")
    # Nothing is left to fill in, so the next one starts by itself.
    assert _wait(board, "waiting")["parameters"]["file"] == "abc123"


@pytest.mark.io
def test_a_run_that_recorded_no_fingerprint_is_said(open_panel: Open, folder: Path) -> None:
    check, change = SET["runbooks"]
    change = {**change, "hide": ["file"],
              "parameters": {"account": "a", "file": "$(Check.fingerprint)"}}
    path = _write(folder, runbooks=[check, change], environments={},
                  variables={"Region": "west", "Account": "db"})
    board = open_panel(f"--set={path}")
    board.start(_page(board), {"account": "", "file": ""}, "")
    _wait(board, "succeeded")
    board.choose(_page(board), 1)
    assert board.now()["needs"] == "Check's last run left no fingerprint"


@pytest.mark.io
def test_the_page_shows_the_text_a_run_works_from(open_panel: Open, folder: Path) -> None:
    check, change = SET["runbooks"]
    path = _write(folder, environments={}, variables={"Region": "west", "Account": "db"}, runbooks=[
        {**check, "show": {"parameter": "file"}},
        {**change, "parameters": {"account": "a", "file": str(folder / "$(Check.run).json")},
         "hide": ["file"], "show": {"parameter": "file", "part": "asked"}}])
    (folder / "plans").mkdir()
    asked = folder / "plans" / "ask.txt"
    asked.write_text("Say hello.\n\nTwice.\n", encoding="utf-8")
    board = open_panel(f"--set={path}")
    assert board.about()["show"] == {"parameter": "file", "name": "file"}
    assert board.shown(str(asked)) == {"text": "Say hello.\n\nTwice.\n"}
    for other in ("", str(path), str(folder / "plans" / ".." / path.name), "nothing.txt"):
        assert board.shown(other) == {"text": ""}

    board.start(_page(board), {"account": "", "file": str(asked)}, "")
    run = _wait(board, "succeeded")["run_id"]
    _wait(board, "waiting")
    board.choose(_page(board), 0)
    assert board.shown("")["text"].startswith("Say hello.")  # the run's own
    board.choose(_page(board), 1)
    assert board.shown("") == {"text": ""}
    (folder / f"{run}.json").write_text('{"asked": "Say hello."}', encoding="utf-8")
    assert board.about()["show"]["name"] == "asked"
    assert board.shown(str(path)) == {"text": "Say hello."}  # what is typed doesn't count


@pytest.mark.io
@pytest.mark.parametrize("value", ["$(Region).txt", "west.txt"])
def test_a_tick_box_gives_the_sets_value_or_nothing(
    open_panel: Open, folder: Path, value: str,
) -> None:
    check, _ = SET["runbooks"]
    path = _write(folder, environments={}, variables={"Region": "west", "Account": "db"}, runbooks=[
        {**check, "browse": {},
         "tick": {"parameter": "file", "label": "Use a file", "value": value}}])
    for sent, got in (("yes", "west.txt"), ("C:/elsewhere", "west.txt"), ("", "")):
        board = open_panel(f"--set={path}")
        about = board.about()
        assert about["tick"] == {"parameter": "file", "label": "Use a file"}
        assert "file" not in [field["name"] for field in about["fields"]]
        board.start(_page(board), {"account": "", "file": sent}, "")
        finished = _wait(board, "succeeded")
        assert finished["parameters"].get("file", "") == got
        assert board.now()["parameters"].get("file", "") == got
        board.driver.new(finished["run_id"])
        ready = board.now()
        assert ready["run_id"] is None and ready["parameters"] is None


@pytest.mark.io
def test_one_press_goes_on_until_a_person_is_needed(open_panel: Open, folder: Path) -> None:
    path = _write(folder)
    board = open_panel(f"--set={path}")
    board.use(_page(board), "Test")
    board.start(_page(board), {"account": "", "file": ""}, "")
    first = _wait(board, "succeeded")["run_id"]
    waiting = _wait(board, "waiting")  # Change needs an approval
    assert board.about()["set"]["at"] == 1 and waiting["parameters"] == {"account": "own-db"}
    board.choose(_page(board), 0)  # going back to look stays there
    assert board.now()["run_id"] == board.now()["run_id"] == first

    # A run that still needs someone is never put away.
    board.driver.new(first)
    board.start(_page(board), {"account": "", "file": ""}, "")
    second = _wait(board, "succeeded")["run_id"]
    assert board.now()["run_id"] == second and board.about()["set"]["at"] == 0
    board.choose(_page(board), 1)
    assert board.now()["run_id"] == waiting["run_id"]

    # One that finished is, so the set can go round again.
    board.driver.approve(waiting["run_id"], waiting["stage"], waiting["for_approval"])
    _wait(board, "succeeded")
    board.choose(_page(board), 0)
    board.driver.new(second)
    assert board.now()["boards"][1]["state"] == "succeeded"
    board.start(_page(board), {"account": "", "file": ""}, "")
    assert board.now()["boards"][1]["state"] != "succeeded"  # not done for this job yet
    _wait(board, "succeeded")
    assert board.now()["run_id"] != waiting["run_id"] and board.about()["set"]["at"] == 1
    _wait(board, "waiting")


@pytest.mark.io
def test_the_next_runbook_waits_if_a_box_is_empty(open_panel: Open, folder: Path) -> None:
    check, change = SET["runbooks"]
    board = open_panel(f"--set={_write(folder, runbooks=[check, {**change, 'parameters': {}}])}")
    board.use(_page(board), "Test")
    board.start(_page(board), {"account": "", "file": ""}, "")
    _wait(board, "succeeded")
    now = board.now()
    assert board.about()["set"]["at"] == 1
    assert (now["state"], now["message"], now["buttons"]) == ("ready", None, ["start"])


@pytest.mark.io
def test_a_web_address_left_for_a_person_is_shown_and_the_next_runbook_waits(
    open_panel: Open, folder: Path,
) -> None:
    check, change = SET["runbooks"]
    ask = {**check, "runbook": "MODULE:ask", "link": "Open pull request",
           "labels": {"file": "Request"}}
    board = open_panel(f"--set={_write(folder, runbooks=[ask, change])}")
    board.use(_page(board), "Test")
    assert board.now()["link"] is None and board.about()["labels"] == {"file": "Request"}
    board.start(_page(board), {"account": "", "file": ""}, "")
    done = _wait(board, "succeeded")
    assert (done["link"]["name"], done["link"]["url"]) == (
        "Open pull request", "https://example.com/pull/7")
    assert done["link"]["your_turn"]
    now = board.now()
    assert (now["run_id"], now["boards"][1]["state"]) == (done["run_id"], "ready")
    while board.now()["link"]["picture"] == "taking":
        time.sleep(0.01)
    shown = board.pictures.ready()
    assert shown["address"] == done["link"]["url"] and shown["picture"] is not None


@pytest.mark.io
def test_the_page_shows_while_a_later_stage_waits_and_an_unneeded_stage_stays_dark(
    open_panel: Open, folder: Path,
) -> None:
    ask = {**SET["runbooks"][0], "runbook": "MODULE:askagain", "link": "Open pull request"}
    board = open_panel(f"--set={_write(folder, runbooks=[ask])}")
    board.use(_page(board), "Test")
    board.start(_page(board), {"account": "", "file": ""}, "")
    waiting = _wait(board, "waiting")
    assert waiting["link"]["url"] == "https://example.com/pull/7"
    assert not waiting["link"]["your_turn"]  # the merge is still the run's to do
    assert [stage["idle"] for stage in waiting["stages"]] == [False, True, False]
    assert [stage["idle"] for stage in waiting["boards"][0]["stages"]] == [False, True, False]


def open_panel_with_two(open_panel: Open, folder: Path) -> Board:
    _write(folder)
    _write(folder, "other", name="another")
    board = open_panel()
    listed = board.sets()
    assert listed["folder"] == str(folder)
    assert [one["name"] for one in listed["things"]] == ["another", "Failover"]
    return board


def test_a_page_that_is_out_of_date_cannot_start_the_wrong_runbook(
    open_panel: Open, folder: Path,
) -> None:
    board = open_panel(f"--set={_write(folder)}")
    board.use(_page(board), "Prod")
    old = _page(board)
    board.choose(old, 1)
    with pytest.raises(Refused, match="moved on"):
        board.start(old, {}, "")
    with pytest.raises(Refused, match="moved on"):
        board.choose(old, 0)
    with pytest.raises(Refused, match="moved on"):
        board.use(old, "Test")


def test_a_set_that_does_not_load_leaves_the_last_one(open_panel: Open, folder: Path) -> None:
    board = open_panel(f"--set={_write(folder)}")
    gone = [{"name": "Gone", "runbook": "no_such_module:x"}]
    _write(folder, "gone", runbooks=gone)
    strange = [{**SET["runbooks"][0], "parameters": {"acount": "x"}}]
    _write(folder, "strange", runbooks=strange)
    for name, why in (("gone.json", "no_such_module"), ("strange.json", "acount"),
                      ("../secret.json", "isn't in the folder")):
        with pytest.raises(Refused, match=why):
            board.pick(name)
    assert board.about()["set"]["name"] == "Failover"


def test_files_are_picked_from_the_parameters_own_folder(
    open_panel: Open, folder: Path,
) -> None:
    board = open_panel(f"--set={_write(folder)}")
    with pytest.raises(Refused, match="can't be read"):
        board.files("file")
    (folder / "plans" / "inside").mkdir(parents=True)
    (folder / "plans" / "a.txt").touch()
    (found,) = board.files("file")["things"]
    assert found["name"] == "a.txt" and Path(found["pick"]) == (folder / "plans/a.txt").resolve()
    with pytest.raises(Refused):
        board.files("account")


def test_values_can_be_given_when_it_opens(open_panel: Open, folder: Path) -> None:
    board = open_panel(f"--set={_write(folder)}", "--parameter=file=plan.txt", "--resource=mine")
    about = board.about()
    assert (about["fields"][1]["value"], about["resource"]) == ("plan.txt", "mine")
    assert board.now()["run_id"] is None


@pytest.mark.parametrize("in_set", [True, False])
def test_picks_are_kept_beside_the_sqlite_file(
    open_panel: Open, tmp_path: Path, folder: Path, in_set: bool,
) -> None:
    board = open_panel(f"--set={_write(folder)}" if in_set
                       else f"--runbook=set_demo_{tmp_path.name}:plan",
                       f"--sqlite-path={tmp_path / 'store' / 'runs.db'}")
    board.keep_crew("Codex", "coder=sol:low")
    assert json.loads((tmp_path / "store" / "droid-crews.json").read_text(encoding="utf-8")) == {
        "Codex": "coder=sol:low"}


@pytest.mark.parametrize("models,given,crew", [
    ("Codex", "", "coder=sol:low"), ("Codex", "coder=sol:max", "coder=sol:max"),
    ("ClaudeCode", "", "")])  # it has no roles here
def test_a_runbook_that_starts_by_itself_has_the_picks_that_were_kept(
    open_panel: Open, folder: Path, monkeypatch: pytest.MonkeyPatch, models: str, given: str,
    crew: str,
) -> None:
    check, _ = SET["runbooks"]
    plan = {"name": "Plan", "runbook": "MODULE:plan", "resource": "demo",
            "parameters": {"models": models, **({"crew": given} if given else {})}}
    board = open_panel(f"--set={_write(folder, runbooks=[check, plan])}")
    board.use(_page(board), "Test")
    board.keep_crew("Codex", "coder=sol:low")
    board.keep_crew("ClaudeCode", "coder=opus:low")
    started: list[object] = []
    monkeypatch.setattr(board, "start", lambda page, values, resource: started.append(values))
    board._move_on(_page(board), [{"state": "succeeded", "run_id": "1", "your_turn": False},
                                  {"state": "ready", "run_id": None}])
    assert started == [{"models": models, "crew": crew}]


def test_the_page_knows_the_crew_that_a_set_hides(
    open_panel: Open, folder: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = {"name": "Plan", "runbook": "MODULE:plan", "resource": "demo", "hide": ["crew"],
            "parameters": {"models": "Codex", "crew": "coder=$(Model):low"}}
    board = open_panel(
        f"--set={_write(folder, runbooks=[plan], variables={'Model': 'sol'}, required=[])}")
    about = board.about()
    assert [field["name"] for field in about["fields"]] == ["models"]
    assert (about["droids"]["value"], about["droids"]["crew"]) == ("Codex", "coder=sol:low")
    # A run's own counts, once it has its records.
    for parameters, crew in ((None, "coder=sol:low"), ({}, "")):
        run: dict[str, Any] = {"run_id": "7", "parameters": parameters}
        monkeypatch.setattr(board.driver, "now", lambda run=run: run)
        assert board.about()["droids"]["crew"] == crew


def test_what_the_command_refuses(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, open_panel: Open,
) -> None:
    path = _write(folder)
    for argv, why in [
        (["--runbook=a:b", f"--set={path}"], "not both"),
        ([f"--set={path}", "--run-id=7"], "--runbook"),
        ([f"--set={path}", "--parameter=nope=1"], "nope"),
        (["--parameter=file=1"], "need --runbook or --set"),
        ([f"--set={folder / 'none.json'}"], "none.json"),
        (["--sets=nowhere"], "nowhere"),
    ]:
        code, text = _ui(*argv)
        assert code == EXIT_USAGE and why in text


def test_the_sample_set_loads(open_panel: Open, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).parents[1]
    monkeypatch.chdir(root)
    monkeypatch.syspath_prepend(str(root))
    board = open_panel(f"--set={root / 'samples/sets/hello.json'}")
    board.use(_page(board), "Test")
    assert board.about()["fields"][0]["value"] == "./hello-test.json"


# New job

@pytest.mark.io
def test_a_new_job_puts_every_run_away_and_the_command_line_finds_what_it_starts(
    open_panel: Open, folder: Path,
) -> None:
    file = _write(folder)
    board = open_panel(f"--set={file}")
    board.use(_page(board), "Prod")
    board.start(_page(board), {}, "")
    first = _wait(board, "succeeded")["run_id"]
    _wait(board, "waiting")  # Change has started by itself, and needs its OK

    board.new_job(_page(board))
    now = board.now()
    assert (now["run_id"], board.about()["set"]["at"]) == (None, 0)
    assert [one["state"] for one in now["boards"]] == ["ready", "ready"]

    board.use(_page(board), "Prod")
    board.start(_page(board), {}, "")
    second = _wait(board, "succeeded")["run_id"]
    assert second != first and second.endswith("-Check")
    out = io.StringIO()
    job = second.removesuffix("-Check")
    code = main(["status", f"--set={file}", f"--run-id={job}", "--name=Check", "--store=sqlite"],
                environ={}, stdout=out)
    assert code == 0, out.getvalue()
    assert second in out.getvalue()


@pytest.mark.io
def test_runs_from_before_a_new_job_do_not_come_back(open_panel: Open, folder: Path) -> None:
    two = [{**SET["runbooks"][0]}, {**SET["runbooks"][1], "name": "Change"}]
    file = _write(folder, environments={}, variables={"Account": "a", "Region": "west"},
                  runbooks=two)
    board = open_panel(f"--set={file}")
    board.start(_page(board), {}, "")
    _wait(board, "succeeded")
    _wait(board, "waiting")
    assert open_panel(f"--set={file}").about()["set"]["at"] == 1  # it goes on from there
    board.new_job(_page(board))
    again = open_panel(f"--set={file}")
    assert again.about()["set"]["at"] == 0
    assert [one["state"] for one in again.now()["boards"]] == ["ready", "ready"]

