"""Variable groups: values kept once, and used by any runbook set."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from astromech.panel import Board, Driver, Refused
from astromech.panel.driver import Commands, Field
from astromech.panel.groups import GroupError, Library, read_library, write_library
from astromech.panel.sets import Book, load_set

SET = Path("/sets/deploy.json")


def _write(folder: Path, name: str = "deploy", **changes: Any) -> Path:
    path = folder / f"{name}.json"
    path.write_text(json.dumps({"runbooks": [
        {"name": "Plan", "runbook": "a:plan", "resource": "$(Repo)",
         "parameters": {"branch": "$(Branch)"}},
        {"name": "Build", "runbook": "a:build", "resource": "$(Repo)",
         "parameters": {"branch": "$(Branch)"}},
    ], **changes}), encoding="utf-8")
    return path


def _open_book(folder: Path, book: Book, run_id: str | None = None) -> Driver:
    def read_status(run_id: str) -> dict[str, Any]:
        return {"outcome": "succeeded", "stage": None, "stages": [], "resource_id": "r",
                "message": "", "run": {"parameters": {}}, "runbook_version": {"state": "ok"}}

    return Driver(
        runbook_id=book.name, version="1", stages=[], fields=[Field("branch", required=True)],
        lists_parameters=True, resource=book.resource, user="me", folder=folder, run_id=run_id,
        commands=Commands(program=["none"], flags=[], environ={}, shown=lambda *_: ""),
        read_status=read_status)


def _board(folder: Path, **changes: Any) -> Board:
    board = Board(folder=folder, open_book=lambda book: _open_book(folder, book),
                  groups=folder / "state" / "variable-groups.json")
    board.load(_write(folder, **changes))
    return board


def _save(board: Board, name: str, old: str | None = None, **variables: str) -> None:
    board.save_group(board.about()["groups"]["version"], old, name, list(variables.items()))


def _use(board: Board, name: str, runbook: str | None = None, used: bool = True) -> None:
    board.use_group(board.about()["page"], name, used, runbook)


def _boxes(board: Board) -> list[tuple[str, str]]:
    about = board.about()
    [branch] = about["fields"]
    return [(about["resource"], about["resource_note"]), (branch["value"], branch["note"])]


def test_a_group_for_everything_fills_every_runbook(tmp_path: Path) -> None:
    board = _board(tmp_path)
    assert board.about()["groups"]["unset"] == ["Repo", "Branch"]
    assert _boxes(board)[0] == ("", "Nothing sets Repo. Put it in a variable group")
    _save(board, "astromech", Repo="me/astromech", Branch="develop")
    assert _boxes(board)[0][0] == ""  # nobody has picked it yet
    _use(board, "astromech")
    filled = [("me/astromech", "From astromech"), ("develop", "From astromech")]
    assert _boxes(board) == filled and board.about()["groups"]["unset"] == []
    board.choose(board.about()["page"], 1)
    assert _boxes(board) == filled


def test_a_group_for_one_runbook_beats_the_one_for_everything(tmp_path: Path) -> None:
    board = _board(tmp_path)
    _save(board, "astromech", Repo="me/astromech", Branch="develop")
    _save(board, "hotfix", Branch="hotfix-7")
    _use(board, "astromech")
    _use(board, "hotfix", "Build")
    assert _boxes(board)[1] == ("develop", "From astromech")
    board.choose(board.about()["page"], 1)
    assert _boxes(board)[1] == ("hotfix-7", "From hotfix")
    _use(board, "hotfix", used=False)
    assert _boxes(board)[1] == ("develop", "From astromech")


def test_which_value_wins(tmp_path: Path) -> None:
    loaded = load_set(_write(
        tmp_path, variables={"A": "set", "B": "set", "C": "set", "D": "set", "E": "set"},
        environments={"Test": {"A": "test", "B": "test", "C": "test"}},
        runbooks=[{"name": "Plan", "runbook": "a:b", "variables": {"A": "own", "B": "own"}}]))
    library = Library().save(None, "one", [("A", "one")]).save(
        None, "all", [(name, "all") for name in "ABCD"])
    groups = library.use(SET, "one", "Plan").use(SET, "all", None).used_by(SET)
    values = [loaded.value(loaded.books[0], f"$({name})", "Test", groups=groups).text
              for name in "ABCDE"]
    assert values == ["one", "own", "test", "all", "set"]


def test_a_missing_value_stops_the_run(tmp_path: Path) -> None:
    board = _board(tmp_path)
    with pytest.raises(Refused, match="Nothing sets Branch"):
        board.start(board.about()["page"], {"branch": ""}, "typed")
    assert board.now()["run_id"] is None


def test_another_set_uses_the_same_group_its_own_way(tmp_path: Path) -> None:
    board = _board(tmp_path)
    _save(board, "astromech", Repo="me/astromech", Branch="develop")
    _use(board, "astromech")
    board.load(_write(tmp_path, "other"))
    [group] = board.about()["groups"]["all"]
    assert (group["name"], group["used"]) == ("astromech", False)
    board.load(tmp_path / "deploy.json")
    assert _boxes(board)[1][0] == "develop"


def test_a_change_made_by_another_panel_is_picked_up(tmp_path: Path) -> None:
    mine, theirs = _board(tmp_path), _board(tmp_path)
    _save(mine, "astromech", Repo="me/astromech", Branch="develop")
    _use(mine, "astromech")
    page, version = mine.about()["page"], mine.about()["groups"]["version"]
    _save(theirs, "astromech", old="astromech", Repo="me/astromech", Branch="main")
    with pytest.raises(Refused, match="moved on"):  # not what the page showed
        mine.start(page, {"branch": ""}, "")
    with pytest.raises(Refused, match="changed somewhere else"):
        mine.save_group(version, "astromech", "astromech", [("Repo", "x")])
    assert _boxes(mine)[1][0] == "main"


def test_what_a_group_is_for_is_fixed_while_the_set_has_a_run(tmp_path: Path) -> None:
    board = Board(folder=tmp_path, groups=tmp_path / "variable-groups.json",
                  open_book=lambda book: _open_book(tmp_path, book, run_id="7"))
    board.load(_write(tmp_path))
    _save(board, "astromech", Repo="me/astromech")
    with pytest.raises(Refused, match="New run"):
        _use(board, "astromech")


def test_a_panel_for_one_runbook_has_no_groups(tmp_path: Path) -> None:
    board = Board(_open_book(tmp_path, Book("Plan", "a:b", "", {}, {}, None, {})))
    assert board.about()["groups"] is None
    with pytest.raises(Refused, match="Pick a runbook set"):
        board.save_group(0, None, "a", [("Repo", "x")])


@pytest.mark.parametrize(("name", "pairs", "why"), [
    (" ", [("Repo", "x")], "short name"),
    ("TAKEN", [("Repo", "x")], "already a group"),
    ("new", [("", "")], "at least one"),
    ("new", [("Repo", " ")], "Repo needs a value"),
    ("new", [("", "x")], "no name"),
    ("new", [("my repo", "x")], "no spaces"),
    ("new", [("Repo", "x"), ("repo", "y")], "twice"),
    ("new", [("Plan.run", "x")], "what a runbook left"),
    ("new", [("Plan.fingerprint", "x")], "what a runbook left"),
    ("new", [("Repo", "$(Other)")], "another variable"),
])
def test_a_group_that_would_not_work_is_refused(
    name: str, pairs: list[tuple[str, str]], why: str,
) -> None:
    library = Library().save(None, "taken", [("Branch", "x")])
    with pytest.raises(GroupError, match=why):
        library.save(None, name, pairs)


def test_two_groups_for_the_same_thing_cannot_set_the_same_name() -> None:
    library = Library().save(None, "one", [("Repo", "a")]).save(None, "two", [("Repo", "b")])
    library = library.use(SET, "one", None)
    with pytest.raises(GroupError, match="one and two both set Repo for everything"):
        library.use(SET, "two", None)
    library = library.use(SET, "two", "Plan")
    library = library.save(None, "three", [("Branch", "c")]).use(SET, "three", None)
    with pytest.raises(GroupError, match="both set Repo"):  # a later edit counts too
        library.save("three", "three", [("Repo", "c")])


def test_a_new_name_keeps_its_sets_and_a_deleted_group_leaves_them() -> None:
    library = Library().save(None, "one", [("Repo", "a")]).use(SET, "one", "Plan")
    library = library.save("one", "two", [("Repo", "b")])
    [group] = library.used_by(SET)
    assert (group.name, group.runbook, group.variables) == ("two", "Plan", {"Repo": "b"})
    library = library.delete("two")
    assert library.groups == {} and library.used_by(SET) == []


def test_groups_are_kept_in_a_file(tmp_path: Path) -> None:
    path = tmp_path / "new folder" / "variable-groups.json"
    assert read_library(path) == Library()
    library = Library().save(None, "Zo\u00eb", [("Repo", "a")]).use(SET, "Zo\u00eb", None)
    write_library(path, library)
    assert read_library(path) == library
    assert [one.name for one in path.parent.iterdir()] == [path.name]


@pytest.mark.parametrize("text", [
    "{", "[]", "{}", '{"groups": {"a": {"b": 1}}, "used": {}}',
    '{"groups": {}, "used": {"set": {"gone": null}}}',
])
def test_a_broken_file_is_said_and_left_alone(tmp_path: Path, text: str) -> None:
    board = _board(tmp_path)
    path = tmp_path / "state" / "variable-groups.json"
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8")
    with pytest.raises(Refused, match="variable groups"):
        board.save_group(0, None, "a", [("Repo", "x")])
    assert path.read_text(encoding="utf-8") == text
