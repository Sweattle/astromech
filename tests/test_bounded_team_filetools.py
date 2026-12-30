"""What an agent that Astromech runs can do with files, and that it can't get out of its folder."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from samples.cli.bounded_team import filetools
from samples.cli.bounded_team.filetools import Files, ToolError

ALL = ("Read", "Grep", "Glob", "Edit", "Write")


@pytest.fixture
def top(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    top = tmp_path / "work"
    (top / "src").mkdir(parents=True)
    (top / ".git").mkdir()
    (top / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (top / "src" / "a.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (top / "notes.md").write_bytes(b"Two\r\nlines\r\n")
    (tmp_path / "secret.txt").write_text("s3cret", encoding="utf-8")
    monkeypatch.setattr(filetools, "all_files", lambda work: ["notes.md", "src/a.py"])
    return top


def use(top: Path, name: str, **given: Any) -> str:
    return Files(top, ALL).use(name, json.dumps(given))


@pytest.mark.parametrize("path", [
    "../secret.txt", "src/../../secret.txt", "..\\secret.txt", "/etc/passwd", "C:/Windows/win.ini",
    "C:notes.md", "notes.md:hidden", ".git/config", ".GIT/config", "src/../.git/config",
    ".git./config", ".git /config", "GIT~1/config", "sub/.git/hooks/x", "", "a\0b"])
def test_nothing_outside_the_folder_or_of_gits_can_be_read_or_changed(
        top: Path, path: str) -> None:
    before = {file: file.read_bytes() for file in top.parent.rglob("*") if file.is_file()}
    for name, more in (("read_file", {}), ("write_file", {"text": "x"}),
                       ("edit_file", {"old": "s", "new": "x"})):
        with pytest.raises(ToolError):
            use(top, name, path=path, **more)
    assert before == {file: file.read_bytes() for file in top.parent.rglob("*") if file.is_file()}


def test_a_link_that_leads_out_is_not_followed(top: Path) -> None:
    try:
        os.symlink(top.parent, top / "out", target_is_directory=True)
        os.symlink(top / ".git", top / "in", target_is_directory=True)
    except OSError:
        pytest.skip("this account can't make links")
    with pytest.raises(ToolError, match="outside your folder"):
        use(top, "read_file", path="out/secret.txt")
    with pytest.raises(ToolError, match="belongs to Git"):
        use(top, "write_file", path="in/config", text="x")


def test_a_whole_path_is_fine_if_it_is_in_the_folder(top: Path) -> None:
    assert use(top, "read_file", path=str(top / "src" / "a.py")).startswith("1\tone")


def test_a_whole_path_that_lost_its_start_makes_no_copy_of_the_folders(top: Path) -> None:
    lost = "/".join((*top.parts[-2:], "new.py"))
    with pytest.raises(ToolError, match="so that is new.py"):
        use(top, "write_file", path=lost, text="x")
    assert not (top / top.parts[-2]).exists()
    (top / top.parts[-2]).mkdir()  # unless the project has such a folder
    use(top, "write_file", path=lost, text="x")
    use(top, "write_file", path="work/new.py", text="x")  # one name alone can be a new folder


def test_a_role_has_only_its_own_tools(top: Path) -> None:
    looks = Files(top, ("Read", "Grep", "Glob"))
    assert looks.names == ["read_file", "search", "list_files"]
    assert [one["function"]["name"] for one in looks.described()] == looks.names
    with pytest.raises(ToolError, match="no tool called write_file. You have read_file"):
        looks.use("write_file", '{"path": "x", "text": "x"}')
    assert not looks.changes("write_file") and Files(top, ALL).changes("write_file")
    assert Files(top, ("Commands",)).names == []


def test_reading_gives_numbers_and_goes_on_where_it_stopped(top: Path) -> None:
    assert use(top, "read_file", path="src/a.py", first=2, lines=1) == (
        "2\ttwo\n[1 more lines: go on from 3]")
    assert use(top, "read_file", path="src/a.py", first=9) == "[it only has 3 lines]"
    (top / "empty").touch()
    assert use(top, "read_file", path="empty") == "[the file is empty]"
    (top / "picture").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ToolError, match="isn't text"):
        use(top, "read_file", path="picture")
    with pytest.raises(ToolError, match="no file"):
        use(top, "read_file", path="src")
    with pytest.raises(ToolError, match="isn't a whole number"):
        use(top, "read_file", path="src/a.py", first="x")
    (top / "long").write_text("x" * 50_000, encoding="utf-8")
    assert use(top, "read_file", path="long").endswith("[cut short here]")


def test_listing_and_searching(top: Path) -> None:
    assert use(top, "list_files") == "notes.md\nsrc/a.py"
    assert use(top, "list_files", files="*.py") == use(top, "list_files", files="src/*") == "src/a.py"
    assert use(top, "list_files", files="*.c") == "[no file fits that]"
    assert use(top, "search", text="TWO") == "notes.md:1: Two\nsrc/a.py:2: two"
    assert use(top, "search", text="two", files="*.py") == "src/a.py:2: two"
    assert use(top, "search", text="(((") == "[nothing has that in it]"  # it's no pattern
    with pytest.raises(ToolError, match="some text"):
        use(top, "search", text=" ")


def test_a_change_keeps_the_files_own_line_ends(top: Path) -> None:
    use(top, "edit_file", path="notes.md", old="Two\nlines", new="Three\nmore\nlines")
    assert (top / "notes.md").read_bytes() == b"Three\r\nmore\r\nlines\r\n"
    use(top, "write_file", path="notes.md", text="new\n")
    assert (top / "notes.md").read_bytes() == b"new\r\n"
    use(top, "write_file", path="deep/down/b.py", text="b\n")
    assert (top / "deep" / "down" / "b.py").read_bytes() == b"b\n"
    with pytest.raises(ToolError, match="is a folder"):
        use(top, "write_file", path="src", text="x")


def test_an_edit_has_to_fit_one_place(top: Path) -> None:
    for old, says in (("four", "0 times"), ("e", "times"), ("", "old is empty")):
        with pytest.raises(ToolError, match=says):
            use(top, "edit_file", path="src/a.py", old=old, new="x")
    assert (top / "src" / "a.py").read_text(encoding="utf-8") == "one\ntwo\nthree\n"


@pytest.mark.parametrize("given, says", [
    ('{"path": "a', "isn't JSON"), ("[]", "give an object"), ("{}", "path is missing"),
    ('{"path": 1}', "path is missing")])
def test_what_makes_no_sense_is_said(top: Path, given: str, says: str) -> None:
    with pytest.raises(ToolError, match=says):
        Files(top, ALL).use("read_file", given)
