"""`astromech groups`: look after the variable groups from the command line.

Every change goes through the same rules the panel uses (`groups.py`), so what
one refuses the other does too. It needs no runbook and no run store.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .groups import GroupError, Library, read_library, remove_images, write_library
from .sets import load_set


def add_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], parent: argparse.ArgumentParser,
) -> None:
    groups = sub.add_parser("groups", help="list and change the variable groups sets use")
    actions = groups.add_subparsers(dest="action", required=True)

    def action(name: str, help_text: str, *, named: bool = True) -> argparse.ArgumentParser:
        made = actions.add_parser(name, parents=[parent], help=help_text)
        if named:
            made.add_argument("group", help="the group's name")
        return made

    action("list", "list the groups", named=False)
    action("show", "show a group's values and the sets that use it")
    action("create", "make a group").add_argument("pairs", nargs="*", metavar="NAME=VALUE")
    action("set", "set variables in a group").add_argument(
        "pairs", nargs="+", metavar="NAME=VALUE")
    action("remove", "remove a variable from a group").add_argument("variable")
    action("rename", "give a group another name").add_argument("new_name")
    action("delete", "delete a group").add_argument(
        "--even-if-used", action="store_true", help="delete it although a set uses it")
    use = action("use", "say what a group is for in a set")
    use.add_argument("--set", type=Path, required=True, metavar="FILE", help="the runbook set")
    what = use.add_mutually_exclusive_group(required=True)
    what.add_argument("--everything", action="store_true", help="every runbook in the set")
    what.add_argument("--name", metavar="RUNBOOK", help="one runbook of the set")
    what.add_argument("--unused", action="store_true", help="the set doesn't use it")


def _pairs(words: Sequence[str]) -> list[tuple[str, str]]:
    pairs = []
    for word in words:
        name, sep, value = word.partition("=")
        if not sep:
            raise GroupError(f"A variable looks like NAME=VALUE, not {word!r}.")
        pairs.append((name, value))
    return pairs


def _find(library: Library, name: str) -> int:
    number = library.number_of(name)
    if number is None:
        raise GroupError(f"There is no group called {name}.")
    return number


def _shown(library: Library, number: int) -> dict[str, Any]:
    group = library.groups[number]
    return {
        "id": number, "name": group.name, "variables": dict(group.variables),
        "uses": [{"file": place, "runbook": links[number]}
                 for place, links in sorted(library.used.items()) if number in links],
    }


def run(
    args: argparse.Namespace, path: Path | None, line: Callable[[str], None],
) -> dict[str, Any]:
    """Do one action. Returns the result; nothing is written unless it all holds."""
    if path is None:
        raise GroupError("Say where the variable groups are: --groups-file "
                         "(or ASTROMECH_GROUPS_FILE).")
    library = read_library(path)
    result: dict[str, Any] = {"command": "groups", "action": args.action, "outcome": "done"}

    if args.action == "list":
        ordered = sorted(library.groups.items(), key=lambda one: one[1].name.casefold())
        result["groups"] = [_shown(library, number) for number, _ in ordered]
        for _, group in ordered:
            line(f"{group.name}: {', '.join(group.variables)}")
        if not ordered:
            line("There are no variable groups.")
        return result

    if args.action == "create":
        number = library.next_id
        changed = library.save(None, args.group, _pairs(args.pairs))
    else:
        number = _find(library, args.group)
        group = library.groups[number]
        if args.action == "show":
            result["group"] = shown = _shown(library, number)
            line(group.name)
            for name, value in group.variables.items():
                line(f"  {name}={value}")
            line("Used by:" if shown["uses"] else "No set uses it.")
            for use in shown["uses"]:
                line(f"  {use['file']}, for {use['runbook'] or 'everything'}")
            return result
        if args.action == "set":
            stored_names = {name.casefold(): name for name in group.variables}
            new = [(stored_names.get(name.strip().casefold(), name), value)
                   for name, value in _pairs(args.pairs)]
            names = {name.strip().casefold() for name, _ in new}
            kept = [(name, value) for name, value in group.variables.items()
                    if name.casefold() not in names]
            changed = library.save(number, group.name, [*kept, *new])
        elif args.action == "remove":
            target = args.variable.casefold()
            kept = [(name, value) for name, value in group.variables.items()
                    if name.casefold() != target]
            if len(kept) == len(group.variables):
                raise GroupError(f"{group.name} has no variable {args.variable}.")
            changed = library.save(number, group.name, kept)
        elif args.action == "rename":
            changed = library.save(number, args.new_name, list(group.variables.items()))
        elif args.action == "delete":
            users = [Path(place).name for place, links in sorted(library.used.items())
                     if number in links]
            if users and not args.even_if_used:
                raise GroupError(f"{group.name} is used by {', '.join(users)}. Give "
                                 "--even-if-used to delete it anyway.")
            changed = library.delete(number)
        else:  # use
            loaded = load_set(args.set)
            changed = library.set_use(
                loaded.path.resolve(), number, not args.unused, args.name,
                {book.name for book in loaded.books}).checked()

    if changed != library:
        write_library(path, changed)
    if args.action == "delete":
        remove_images(path, number)
    else:
        result["group"] = _shown(changed, number)
    line(f"Variable groups saved in {path}.")
    return result
