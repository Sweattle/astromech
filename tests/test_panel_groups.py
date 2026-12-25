"""Variable groups: values kept once, and used by any runbook set."""

from __future__ import annotations

import base64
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


def _id(board: Board, name: str) -> int:
    [group] = [one for one in board.about()["groups"]["all"] if one["name"] == name]
    number: int = group["id"]
    return number


def _save(board: Board, name: str, old: str | None = None, **variables: str) -> None:
    number = None if old is None else _id(board, old)
    board.save_group(board.about()["groups"]["version"], number, name, list(variables.items()))


def _use(board: Board, name: str, runbook: str | None = None, used: bool = True) -> None:
    board.use_group(board.about()["page"], _id(board, name), used, runbook)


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
    groups = library.use(SET, 1, "Plan").use(SET, 2, None).used_by(SET)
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
        mine.save_group(version, _id(mine, "astromech"), "astromech", [("Repo", "x")])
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
    library = library.use(SET, 1, None)
    with pytest.raises(GroupError, match="one and two both set Repo for everything"):
        library.use(SET, 2, None)
    library = library.use(SET, 2, "Plan")
    library = library.save(None, "three", [("Branch", "c")]).use(SET, 3, None)
    with pytest.raises(GroupError, match="both set Repo"):  # a later edit counts too
        library.save(3, "three", [("Repo", "c")])


def test_a_new_name_keeps_its_sets_and_a_deleted_group_leaves_them() -> None:
    library = Library().save(None, "one", [("Repo", "a")]).use(SET, 1, "Plan")
    library = library.save(1, "two", [("Repo", "b")])
    [group] = library.used_by(SET)
    assert (group.id, group.name, group.runbook, group.variables) == (1, "two", "Plan",
                                                                     {"Repo": "b"})
    library = library.delete(1)
    assert library.groups == {} and library.used_by(SET) == []


def test_groups_are_kept_in_a_file(tmp_path: Path) -> None:
    path = tmp_path / "new folder" / "variable-groups.json"
    assert read_library(path) == Library()
    library = Library().save(None, "Zo\u00eb", [("Repo", "a")]).use(SET, 1, None)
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


# Older files, IDs, copies and where a group is used

PNG = b"\x89PNG\r\n\x1a\n" + b"one"
WEBP = b"RIFF\0\0\0\0WEBPtwo"


def _empty_board(folder: Path) -> Board:
    """With no set loaded."""
    return Board(folder=folder, open_book=lambda book: _open_book(folder, book),
                 groups=folder / "state" / "variable-groups.json")


def _keep(board: Board, number: int | None, name: str, image: dict[str, Any] | None = None) -> int:
    version = board.about()["groups"]["version"]
    return board.save_group(version, number, name, [("Repo", "x")], image)["id"]


def _data(data: bytes) -> dict[str, str]:
    return {"data": base64.b64encode(data).decode()}


def _stored(folder: Path) -> list[bytes]:
    return sorted(path.read_bytes() for path in (folder / "state").glob("*-images/*"))


def test_an_older_file_is_read_and_keeps_its_links(tmp_path: Path) -> None:
    path = tmp_path / "variable-groups.json"
    path.write_text(json.dumps({
        "groups": {"one": {"Repo": "a"}, "two": {"Branch": "b"}},
        "used": {str(SET): {"two": "Plan", "one": None}},
    }), encoding="utf-8")
    library = read_library(path)
    assert read_library(path) == library
    assert [(group.id, group.name, group.runbook) for group in library.used_by(SET)] == [
        (2, "two", "Plan"), (1, "one", None)]
    write_library(path, library)
    assert read_library(path) == library
    assert json.loads(path.read_text(encoding="utf-8"))["next"] == 3


def test_an_id_survives_a_rename_and_is_never_used_again(tmp_path: Path) -> None:
    path = tmp_path / "variable-groups.json"
    library = Library().save(None, "one", [("Repo", "a")]).save(None, "two", [("Repo", "b")])
    library = library.save(2, "renamed", [("Repo", "b")])
    assert library.groups[2].name == "renamed"
    write_library(path, library.delete(2))
    after = read_library(path).save(None, "three", [("Repo", "c")])
    assert sorted(after.groups) == [1, 3]


def test_a_copy_has_its_own_variables_and_image_and_no_sets(tmp_path: Path) -> None:
    board = _board(tmp_path)
    first = _keep(board, None, "one", _data(PNG))
    _use(board, "one")
    name = board.about()["groups"]["all"][0]["copy"]
    second = _keep(board, None, name, {"copy": first})
    copied = board.about()["groups"]["all"][1]
    assert (second, copied["name"], copied["variables"], copied["uses"]) == (
        2, "one copy", {"Repo": "x"}, [])
    assert _stored(tmp_path) == [PNG, PNG]
    _keep(board, first, "one", _data(WEBP))
    assert board.image(second)["image"] == f"data:image/png;base64,{_data(PNG)['data']}"


def test_a_group_shows_every_set_that_uses_it(tmp_path: Path) -> None:
    board = _board(tmp_path)
    _save(board, "astromech", Repo="me/astromech")
    _use(board, "astromech")
    board.load(_write(tmp_path, "other"))
    _use(board, "astromech", "Build")
    assert board.about()["groups"]["all"][0]["uses"] == [
        {"file": str((tmp_path / "deploy.json").resolve()), "runbook": None},
        {"file": str((tmp_path / "other.json").resolve()), "runbook": "Build"}]
    _use(board, "astromech", used=False)
    assert len(board.about()["groups"]["all"][0]["uses"]) == 1


def test_the_library_opens_with_no_set_loaded(tmp_path: Path) -> None:
    board = _empty_board(tmp_path)
    number = _keep(board, None, "one")
    groups = board.about()["groups"]
    assert (groups["set"], groups["unset"], groups["all"][0]["name"]) == (None, [], "one")
    board.delete_group(groups["version"], number)
    assert board.about()["groups"]["all"] == []
    path = tmp_path / "state" / "variable-groups.json"
    path.write_text("{", encoding="utf-8")
    assert "can't be read" in board.about()["groups"]["error"]
    assert board.now()["state"] == "empty"
    with pytest.raises(Refused, match="can't be read"):
        _keep(board, None, "two")
    assert path.read_text(encoding="utf-8") == "{"
    board.load(_write(tmp_path))  # the set can still be picked


# Images

def test_an_image_is_added_replaced_and_removed(tmp_path: Path) -> None:
    board = _empty_board(tmp_path)
    number = _keep(board, None, "one", _data(PNG))
    assert _stored(tmp_path) == [PNG]
    _keep(board, number, "renamed")
    assert board.image(number)["image"] == f"data:image/png;base64,{_data(PNG)['data']}"
    _keep(board, number, "renamed", _data(WEBP))
    assert _stored(tmp_path) == [WEBP]
    assert str(board.image(number)["image"]).startswith("data:image/webp;")
    _keep(board, number, "renamed", {"remove": True})
    assert _stored(tmp_path) == [] and board.image(number) == {"image": None}


@pytest.mark.parametrize(("data", "why"), [
    (_data(b"GIF89a"), "PNG, JPEG and WebP"),
    (_data(b"<svg/>"), "PNG, JPEG and WebP"),
    ({"data": "not base64!"}, "can't be read"),
])
def test_an_image_that_will_not_do_is_refused(
    tmp_path: Path, data: dict[str, str], why: str,
) -> None:
    board = _empty_board(tmp_path)
    number = _keep(board, None, "one", _data(PNG))
    with pytest.raises(Refused, match=why):
        _keep(board, number, "changed", data)
    assert _stored(tmp_path) == [PNG]
    assert board.about()["groups"]["all"][0]["name"] == "one"


def test_a_save_that_fails_leaves_the_old_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    board = _empty_board(tmp_path)
    number = _keep(board, None, "one", _data(PNG))

    def fail(path: Path, library: Library) -> None:
        raise GroupError("The variable groups can't be saved")

    monkeypatch.setattr("astromech.panel.board.write_library", fail)
    with pytest.raises(Refused, match="can't be saved"):
        _keep(board, number, "one", _data(WEBP))
    assert _stored(tmp_path) == [PNG]


def test_deleting_a_group_deletes_only_its_image(tmp_path: Path) -> None:
    board = _empty_board(tmp_path)
    first = _keep(board, None, "one", _data(PNG))
    second = _keep(board, None, "two", _data(WEBP))
    board.delete_group(board.about()["groups"]["version"], first)
    assert _stored(tmp_path) == [WEBP]
    for path in (tmp_path / "state").glob("*-images/*"):
        path.unlink()
    assert board.image(second) == {"image": None}
    _keep(board, None, "three", {"copy": second})  # a missing image stops nothing
    board.delete_group(board.about()["groups"]["version"], second)
    assert [one["name"] for one in board.about()["groups"]["all"]] == ["three"]
