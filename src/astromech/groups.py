"""Variable groups: named values kept once and used by any runbook set.

They live in one JSON file, beside the SQLite store unless somewhere else is
named. Each group has a number, its ID, which stays the same when it is renamed
and is never given to another group. The same file says which groups each set
uses, and whether a group is for everything in the set or for one of its
runbooks. The panel and the command line both use this.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from itertools import combinations
from pathlib import Path
from typing import Any

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
# $(Plan.run) and $(Plan.fingerprint) are what the set's Plan runbook last left.
LEFT = ("run", "fingerprint")
_LONGEST = 100  # characters in a group's name
# What a group's copy of its image is called, after its ID. Empty for no image.
_IMAGE = re.compile(r"([0-9a-f]{16}\.(png|jpg|webp))?")
IMAGE_FOLDER = "variable-group-images"


class GroupError(Exception):
    """The groups can't be used or changed. The message says why."""


@dataclass(frozen=True)
class Group:
    name: str
    variables: Mapping[str, str]
    image: str = ""


@dataclass(frozen=True)
class UsedGroup:
    """A group a set uses."""

    name: str
    runbook: str | None  # the only runbook it is for, or None for everything
    variables: Mapping[str, str]
    id: int = 0


@dataclass(frozen=True)
class Library:
    """Every group, and which ones each set uses. Changing it makes a new one."""

    groups: Mapping[int, Group] = field(default_factory=dict)
    # A set's file -> group's ID -> its runbook, or None for everything.
    used: Mapping[str, Mapping[int, str | None]] = field(default_factory=dict)
    next_id: int = 1  # deleting doesn't lower it, so an ID is never used again

    def used_by(self, set_file: Path) -> list[UsedGroup]:
        return [UsedGroup(self.groups[number].name, runbook, self.groups[number].variables, number)
                for number, runbook in self.used.get(str(set_file), {}).items()]

    def for_set(self, set_file: Path, runbooks: Collection[str]) -> list[UsedGroup]:
        """The groups a set uses. One for a runbook it no longer has counts for nothing."""
        return [group for group in self.used_by(set_file)
                if group.runbook is None or group.runbook in runbooks]

    def number_of(self, name: str) -> int | None:
        """The ID of the group with this name."""
        wanted = name.strip().casefold()
        return next((number for number, group in self.groups.items()
                     if group.name.casefold() == wanted), None)

    def pick(self, word: str, runbooks: Collection[str]) -> tuple[int, str | None]:
        """The group and runbook that NAME or NAME=RUNBOOK means. Either name may
        hold "=", so a whole group's name wins, then every place to split it."""
        number = self.number_of(word)
        if number is not None:
            return number, None
        named = False
        for at, letter in enumerate(word):
            if letter != "=":
                continue
            number = self.number_of(word[:at])
            if number is not None:
                if word[at + 1:] in runbooks:
                    return number, word[at + 1:]
                named = True
        if named:
            raise GroupError("There is no such runbook in this set.")
        raise GroupError(f"There is no group called {word.partition('=')[0]}.")

    def save(self, old: int | None, name: str, pairs: Sequence[tuple[str, str]]) -> Library:
        """Add a group, or replace the one with the ID `old`. Its sets keep using it."""
        return self.changed(old, name, pairs).checked()

    def changed(self, old: int | None, name: str, pairs: Sequence[tuple[str, str]]) -> Library:
        """As `save`, before looking for clashes, so its use can change too."""
        name = name.strip()
        if old is not None and old not in self.groups:
            raise GroupError(f"There is no group called {name} any more.")
        if not name or len(name) > _LONGEST or not name.isprintable():
            raise GroupError("Give the group a short name.")
        if name.casefold() in {one.name.casefold()
                               for number, one in self.groups.items() if number != old}:
            raise GroupError(f"There is already a group called {name}.")
        variables = _checked(pairs)
        if old is None:
            groups = {**self.groups, self.next_id: Group(name, variables)}
            return Library(groups, self.used, self.next_id + 1)
        group = replace(self.groups[old], name=name, variables=variables)
        return replace(self, groups={**self.groups, old: group})

    def with_image(self, number: int, image: str) -> Library:
        group = replace(self.groups[number], image=image)
        return replace(self, groups={**self.groups, number: group})

    def copy_name(self, number: int) -> str:
        """A name for a copy of a group that no group has."""
        name = self.groups[number].name
        taken = {one.name.casefold() for one in self.groups.values()}
        count = 1
        while True:
            end = " copy" if count == 1 else f" copy {count}"
            made = name[:_LONGEST - len(end)].rstrip() + end
            if made.casefold() not in taken:
                return made
            count += 1

    def delete(self, number: int) -> Library:
        self._check_there(number)
        return replace(
            self,
            groups={one: group for one, group in self.groups.items() if one != number},
            used={place: {one: runbook for one, runbook in links.items() if one != number}
                  for place, links in self.used.items()})

    def use(self, set_file: Path, number: int, runbook: str | None) -> Library:
        """Use a group for one runbook of a set, or for everything in it."""
        return self.linked(set_file, number, runbook).checked()

    def linked(self, set_file: Path, number: int, runbook: str | None) -> Library:
        """As `use`, before looking for clashes."""
        self._check_there(number)
        links = {**self.used.get(str(set_file), {}), number: runbook}
        return replace(self, used={**self.used, str(set_file): links})

    def stop_using(self, set_file: Path, number: int) -> Library:
        links = {one: runbook for one, runbook in self.used.get(str(set_file), {}).items()
                 if one != number}
        return replace(self, used={**self.used, str(set_file): links})

    def set_use(
        self, set_file: Path, number: int, used: bool, runbook: str | None,
        runbooks: Collection[str], may_change: Callable[[], None] = lambda: None,
    ) -> Library:
        """Say what a group is for in a set: one runbook, everything or nothing.
        Not yet checked for clashes. `may_change` raises if the set can't change now."""
        links = self.used.get(str(set_file), {})
        if (number in links, links.get(number)) == (used, runbook if used else None):
            return self
        if used and runbook is not None and runbook not in runbooks:
            raise GroupError("There is no such runbook in this set.")
        may_change()
        return (self.linked(set_file, number, runbook) if used
                else self.stop_using(set_file, number))

    def _check_there(self, number: int) -> None:
        if number not in self.groups:
            raise GroupError("That group isn't there any more.")

    def checked(self) -> Library:
        """Itself, if no two groups clash."""
        for place in self.used:
            check_clashes(self.used_by(Path(place)), Path(place).name)
        return self


def check_clashes(used: Sequence[UsedGroup], set_name: str) -> None:
    """Two groups for the same thing can't both set a name: which one won would
    be a guess."""
    for one, other in combinations(used, 2):
        both = sorted(set(one.variables) & set(other.variables))
        if both and one.runbook == other.runbook:
            raise GroupError(
                f"{one.name} and {other.name} both set {', '.join(both)} for "
                f"{one.runbook or 'everything'} in {set_name}. "
                "Take it out of one of them, or use one for a single runbook.")


def groups_path(given: str | None, store: str, sqlite_path: str) -> Path | None:
    """Where the groups file is: the one named, else beside the SQLite database.
    Another store has no place for one unless it is named."""
    if given:
        return Path(os.path.abspath(given))
    if store == "sqlite":
        return Path(os.path.abspath(sqlite_path)).parent / "variable-groups.json"
    return None


def remove_images(groups_file: Path, number: int, keep: str = "") -> None:
    """Delete this group's copies of its image, apart from `keep`. One that
    won't go is left."""
    with suppress(OSError):
        for path in (groups_file.parent / IMAGE_FOLDER).glob(f"{number}-*"):
            if path.name != f"{number}-{keep}":
                with suppress(OSError):
                    path.unlink()


def _checked(pairs: Sequence[tuple[str, str]]) -> dict[str, str]:
    variables: dict[str, str] = {}
    for name, value in ((name.strip(), value.strip()) for name, value in pairs):
        if not name and not value:
            continue  # a line left empty
        if not _NAME.fullmatch(name):
            raise GroupError(f"{name or 'A value with no name'} can't be used. A name starts "
                             "with a letter and has no spaces.")
        if name.rpartition(".")[2] in LEFT and "." in name:
            raise GroupError(f"{name} can't be used: names ending in .run or .fingerprint are "
                             "for what a runbook left.")
        if name.casefold() in {one.casefold() for one in variables}:
            raise GroupError(f"{name} is there twice.")
        if not value:
            raise GroupError(f"{name} needs a value.")
        if "$(" in value:
            raise GroupError(f"{name} can't use another variable in its value.")
        variables[name] = value
    if not variables:
        raise GroupError("Add at least one variable.")
    return variables


def read_library(path: Path) -> Library:
    """The groups in the file. No file yet means no groups yet."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return Library()
    except (OSError, ValueError, RecursionError) as error:
        raise GroupError(f"The variable groups in {path} can't be read: {error}") from error
    try:
        library = _from(raw)
    except (KeyError, TypeError, AttributeError, ValueError):
        library = None
    if library is None:
        raise GroupError(f"{path} doesn't hold variable groups.")
    return library


def _from(raw: Any) -> Library | None:
    """The library the file's JSON says, or None if it isn't one."""
    groups: dict[int, Group] = {}
    used: dict[str, dict[int, str | None]] = {}
    if isinstance(raw["groups"], dict) and "next" not in raw:
        # From before groups had IDs: they are numbered in the file's order.
        numbers = {name: number for number, name in enumerate(raw["groups"], 1)}
        for name, values in raw["groups"].items():
            groups[numbers[name]] = Group(name, dict(values.items()))
        for place, links in raw["used"].items():
            used[place] = {numbers[name]: runbook for name, runbook in links.items()}
        next_id = len(groups) + 1
    else:
        for one in raw["groups"]:
            number = one["id"]
            if type(number) is not int or number < 1 or number in groups:
                return None
            groups[number] = Group(one["name"], dict(one["variables"].items()), one["image"])
        for place, links in raw["used"].items():
            used[place] = {number: runbook for number, runbook in links}
        next_id = raw["next"]
        if type(next_id) is not int or next_id <= max(groups, default=0):
            return None
    good = all(isinstance(group.name, str) and isinstance(group.image, str)
               and _IMAGE.fullmatch(group.image)
               and all(isinstance(value, str) for value in group.variables.values())
               for group in groups.values())
    good = good and all(type(number) is int and number in groups
                        and isinstance(runbook, str | None)
                        for links in used.values() for number, runbook in links.items())
    return Library(groups, used, next_id) if good else None


def write_library(path: Path, library: Library) -> None:
    """Replace the variable groups' file."""
    text = json.dumps({
        "next": library.next_id,
        "groups": [{"id": number, "name": group.name, "variables": dict(group.variables),
                    "image": group.image} for number, group in library.groups.items()],
        "used": {place: list(links.items()) for place, links in library.used.items()},
    }, indent=2, ensure_ascii=False)
    try:
        replace_file(path, text + "\n")
    except OSError as error:
        raise GroupError(f"The variable groups can't be saved: {error}") from error


def replace_file(path: Path, text: str, *, private: bool = False) -> None:
    """Write the file in one step. If that fails, what was there stays. A `private` one can
    only be read by its owner. On Windows the folder it is in decides that."""
    new = path.with_name(f"{path.name}.{os.getpid()}.new")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if private:
            new.unlink(missing_ok=True)  # one that was left keeps the permissions it had
            made = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with open(made, "w", encoding="utf-8") as file:
                file.write(text)
        else:
            new.write_text(text, encoding="utf-8")
        os.replace(new, path)
    except OSError:
        new.unlink(missing_ok=True)
        raise
