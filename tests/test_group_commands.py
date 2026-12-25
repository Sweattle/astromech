"""`astromech groups`."""

from __future__ import annotations

import io
import json
from pathlib import Path

from astromech.cli import EXIT_USAGE, main


def test_the_groups_command_keeps_the_rules(tmp_path: Path) -> None:
    file = tmp_path / "groups.json"
    a_set = tmp_path / "deploy.json"
    a_set.write_text(json.dumps({"runbooks": [{"name": "Plan", "runbook": "m:plan"}]}),
                     encoding="utf-8")

    def groups(*argv: str) -> tuple[int, str]:
        out = io.StringIO()
        code = main(["groups", *argv, "--groups-file", str(file)], environ={}, stdout=out)
        return code, out.getvalue()

    for argv in (("create", "One", "Repo=a"), ("create", "Two", "Repo=b"),
                 ("use", "One", "--set", str(a_set), "--everything")):
        assert groups(*argv)[0] == 0

    saved = file.read_bytes()
    refused: list[tuple[tuple[str, ...], str]] = [
        (("create", "one", "Repo=x"), "There is already a group called one."),
        (("create", "Three"), "Add at least one variable."),
        (("set", "One", "bad name=x"), "can't be used"),
        (("remove", "One", "Repo"), "Add at least one variable."),
        (("use", "Two", "--set", str(a_set), "--everything"), "One and Two both set Repo"),
        (("use", "Two", "--set", str(a_set), "--name", "Nope"),
         "There is no such runbook in this set."),
        (("delete", "One"), "One is used by deploy.json."),
    ]
    for words, why in refused:
        code, text = groups(*words)
        assert code == EXIT_USAGE and why in text, text
        assert file.read_bytes() == saved

    assert groups("rename", "One", "First")[0] == 0
    code, text = groups("show", "First")
    assert code == 0 and "Repo=a" in text and "for everything" in text
    assert groups("delete", "First", "--even-if-used")[0] == 0
    code, text = groups("list")
    assert code == 0 and text.splitlines() == ["Two: Repo"]
