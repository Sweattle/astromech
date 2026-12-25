"""Variable groups: named values kept once and used by any runbook set.

They live in one JSON file, beside the SQLite store. The same file says which
groups each set uses, and whether a group is for everything in the set or for
one of its runbooks.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
# $(Plan.run) and $(Plan.fingerprint) are what the set's Plan runbook last left.
LEFT = ("run", "fingerprint")
_LONGEST = 100  # characters in a group's name


class GroupError(Exception):
    """The groups can't be used or changed. The message says why."""


@dataclass(frozen=True)
class UsedGroup:
    """A group a set uses."""

    name: str
    runbook: str | None  # the only runbook it is for, or None for everything
    variables: Mapping[str, str]


@dataclass(frozen=True)
class Library:
    """Every group, and which ones each set uses. Changing it makes a new one."""

    groups: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # A set's file -> group -> its runbook, or None for everything.
    used: Mapping[str, Mapping[str, str | None]] = field(default_factory=dict)

    def used_by(self, set_file: Path) -> list[UsedGroup]:
        return [UsedGroup(name, runbook, self.groups[name])
                for name, runbook in self.used.get(str(set_file), {}).items()]

    def save(self, old: str | None, name: str, pairs: Sequence[tuple[str, str]]) -> Library:
        """Add a group, or replace the one called `old`. Its sets keep using it."""
        name = name.strip()
        if old is not None and old not in self.groups:
            raise GroupError(f"There is no group called {old} any more.")
        if not name or len(name) > _LONGEST or not name.isprintable():
            raise GroupError("Give the group a short name.")
        if name.casefold() in {one.casefold() for one in self.groups if one != old}:
            raise GroupError(f"There is already a group called {name}.")
        variables = _checked(pairs)
        groups = {one: values for one, values in self.groups.items() if one != old}
        groups[name] = variables
        used = {place: {name if one == old else one: runbook for one, runbook in links.items()}
                for place, links in self.used.items()}
        return Library(groups, used)._without_clashes()

    def delete(self, name: str) -> Library:
        if name not in self.groups:
            raise GroupError(f"There is no group called {name} any more.")
        return Library(
            {one: values for one, values in self.groups.items() if one != name},
            {place: {one: runbook for one, runbook in links.items() if one != name}
             for place, links in self.used.items()})

    def use(self, set_file: Path, name: str, runbook: str | None) -> Library:
        """Use a group for one runbook of a set, or for everything in it."""
        if name not in self.groups:
            raise GroupError(f"There is no group called {name} any more.")
        links = {**self.used.get(str(set_file), {}), name: runbook}
        return Library(self.groups, {**self.used, str(set_file): links})._without_clashes()

    def stop_using(self, set_file: Path, name: str) -> Library:
        links = {one: runbook for one, runbook in self.used.get(str(set_file), {}).items()
                 if one != name}
        return Library(self.groups, {**self.used, str(set_file): links})

    def _without_clashes(self) -> Library:
        """Two groups for the same thing can't both set a name: which one won
        would be a guess."""
        for place in self.used:
            for one, other in combinations(self.used_by(Path(place)), 2):
                both = sorted(set(one.variables) & set(other.variables))
                if both and one.runbook == other.runbook:
                    raise GroupError(
                        f"{one.name} and {other.name} both set {', '.join(both)} for "
                        f"{one.runbook or 'everything'} in {Path(place).name}. "
                        "Take it out of one of them, or use one for a single runbook.")
        return self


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
        groups, used = raw["groups"], raw["used"]
        good = all(isinstance(value, str) for values in groups.values()
                   for value in values.values())
        good = good and all(name in groups and isinstance(runbook, str | None)
                            for links in used.values() for name, runbook in links.items())
    except FileNotFoundError:
        return Library()
    except (OSError, ValueError, RecursionError) as error:
        raise GroupError(f"The variable groups in {path} can't be read: {error}") from error
    except (KeyError, TypeError, AttributeError):
        good = False
    if not good:
        raise GroupError(f"{path} doesn't hold variable groups.")
    return Library(groups, used)


def write_library(path: Path, library: Library) -> None:
    """Replace the file in one step, so it is never half written."""
    text = json.dumps({"groups": library.groups, "used": library.used},
                      indent=2, ensure_ascii=False)
    new = path.with_name(f"{path.name}.{os.getpid()}.new")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new.write_text(text + "\n", encoding="utf-8")
        os.replace(new, path)
    except OSError as error:
        new.unlink(missing_ok=True)
        raise GroupError(f"The variable groups can't be saved: {error}") from error
