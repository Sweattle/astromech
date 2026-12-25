"""Runbook sets: a JSON file that lists runbooks in the order they are used.

A set can hold variables, and different values for each environment. It can also
use variable groups (see `groups.py`). A parameter says ``$(Name)`` to use one. A
runbook knows nothing about variables: it gets plain text for each parameter.

The panel and the command line both read sets, fill them in and decide what a
run left with this module, so they can't disagree.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .audit import StoredAuditRecord
from .groups import LEFT, UsedGroup

_VARIABLE = re.compile(r"\$\(([^()]*)\)")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_WEB = re.compile(r"https://[^\s\"'<>]+")  # a web address a stage left
_SET_KEYS = {"name", "variables", "required", "environments", "runbooks"}
_BOOK_KEYS = {"name", "runbook", "resource", "parameters", "variables", "log_folder",
              "browse", "hide", "show", "tick", "link", "labels"}


class SetError(Exception):
    """The set can't be used. The message says everything that is wrong."""


class Unfilled(SetError):
    """A box has a variable with no value. A person can fill the box instead."""

    def __init__(self, note: str, name: str | None) -> None:
        super().__init__(f"{note}, or fill in the box yourself.")
        self.note = note
        self.name = name  # the parameter, or None for the resource


@dataclass(frozen=True)
class Value:
    """What one box starts with. `text` is None if a variable has no value."""

    text: str | None
    note: str  # what a person needs to know about it, usually nothing
    by_variable: bool  # a variable fills it, so the box can be left empty
    sources: tuple[str, ...] = ()  # everywhere its parts came from


@dataclass(frozen=True)
class Book:
    """One runbook in a set."""

    name: str
    runbook: str  # package.module:name
    resource: str
    parameters: Mapping[str, str]
    variables: Mapping[str, str]
    log_folder: Path | None
    browse: Mapping[str, Path]  # parameter -> the folder its files are in
    show: Mapping[str, str] = field(default_factory=dict)  # whose file to show the text of
    tick: Mapping[str, str] = field(default_factory=dict)  # a parameter that is a tick box
    labels: Mapping[str, str] = field(default_factory=dict)  # parameter -> what its box is called
    link: str = ""  # what the web address a stage leaves is for
    hide: frozenset[str] = frozenset()  # what gets no box, because the set decides it


@dataclass(frozen=True)
class RunbookSet:
    name: str
    path: Path
    books: tuple[Book, ...]
    variables: Mapping[str, str]
    environments: Mapping[str, Mapping[str, str]]

    def value(
        self, book: Book, template: str, environment: str | None,
        left: Callable[[str, str], str | None] = lambda name, what: None,
        groups: Sequence[UsedGroup] = (),
    ) -> Value:
        """`template` with its variables filled in. The closest value wins: the
        runbook's, then the environment's, then everything's. For a runbook and
        for everything, a group somebody picked beats what the set's file says.
        `left` gives $(Name.run), the run a runbook of this set last finished, and
        $(Name.fingerprint), the last fingerprint that run recorded."""
        own = self.environments[environment] if environment is not None else {}
        # Where from for the note, where from in full, and its values.
        places: list[tuple[str, str, Mapping[str, str]]] = [
            *((group.name, f"group {group.name}", group.variables)
              for group in groups if group.runbook == book.name),
            ("", f"{book.name}'s variables", book.variables),
            (environment or "", f"environment {environment}", own),
            *((group.name, f"group {group.name}", group.variables)
              for group in groups if group.runbook is None),
            ("", "the set's variables", self.variables),
        ]
        missing: list[str] = []
        came_from: list[str] = []
        everywhere: list[str] = []
        before: list[str] = []  # the runbooks whose runs it uses
        unfinished: list[str] = []
        none_left: list[str] = []

        def fill(found: re.Match[str]) -> str:
            name = found[1]
            for place, source, values in places:
                if name in values:
                    came_from.append(place)
                    everywhere.append(source)
                    return values[name]
            if name in _left_by(one.name for one in self.books):
                runbook, _, what = name.rpartition(".")
                value = left(runbook, what)
                if value or not left(runbook, "run"):
                    (before if value else unfinished).append(runbook)
                    if value:
                        everywhere.append(f"{runbook}'s run")
                else:
                    none_left.append(f"{runbook}'s last run left no {what}")
                return value or ""
            missing.append(name)
            return ""

        text = _VARIABLE.sub(fill, template)
        sources = dict.fromkeys(place for place in [*before, *came_from] if place)
        note = f"From {' and '.join(sources)}" if sources else ""
        if none_left:
            note = none_left[0]
        if unfinished:
            note = f"Finish {' and '.join(dict.fromkeys(unfinished))} first"
        if missing:
            names = " or ".join(dict.fromkeys(missing))
            if not any(name in values for name in missing
                       for values in self.environments.values()):
                note = f"Nothing sets {names}. Put it in a variable group"
            elif environment:
                note = f"{environment} has no {names}"
            else:
                note = f"Pick {' or '.join(self.environments)}"
        return Value(None if missing or unfinished or none_left else text, note, "$(" in template,
                     tuple(dict.fromkeys(everywhere)))

    def unset(self, groups: Sequence[UsedGroup]) -> list[str]:
        """The variables its runbooks use that nothing gives a value."""
        somewhere = set(self.variables).union(
            *self.environments.values(), *(group.variables for group in groups))
        runs = _left_by(book.name for book in self.books)
        found = [name for book in self.books
                 for text in (book.resource, *book.parameters.values(), *book.tick.values())
                 for name in _VARIABLE.findall(text)
                 if name not in somewhere and name not in runs and name not in book.variables]
        return list(dict.fromkeys(found))


def _left_by(names: Iterable[str]) -> set[str]:
    """What these runbooks' last runs leave, as variable names."""
    return {f"{name}.{what}" for name in names for what in LEFT}


# -- starting a runbook of a set ----------------------------------------- #

# A template filled in for one runbook of a set.
Fill = Callable[[str], Value]


def hidden_values(book: Book, value: Fill) -> dict[str, Value]:
    """What the set decides, so it gets no box."""
    texts = {"resource": book.resource, **book.parameters}
    return {name: value(text) for name, text in texts.items() if name in book.hide}


def missing(hidden: Mapping[str, Value]) -> str:
    """What stops a hidden parameter from having its value, if anything does."""
    return next((value.note for value in hidden.values() if value.text is None), "")


def check_not_decided(book: Book, typed: Iterable[str]) -> None:
    """Refuse a value for something the set hides."""
    if hidden := sorted(book.hide.intersection(typed)):
        raise SetError(f"The set decides {', '.join(hidden)}.")


def _filled(template: str, typed: str, value: Fill, name: str | None) -> str:
    """An empty box, or one left as the set has it, gets its variable's value."""
    if (typed.strip() and typed != template) or "$(" not in template:
        return typed
    found = value(template)
    if found.text is None:
        raise Unfilled(found.note, name)
    return found.text


def fill_in(
    book: Book, boxes: Mapping[str, str], resource: str, value: Fill,
) -> tuple[dict[str, str], str]:
    """The parameters and resource a run of `book` starts with, from what is in
    its boxes.

    Raises:
        SetError: Saying why it can't start.
    """
    check_not_decided(book, boxes)
    if needs := missing(hidden_values(book, value)):
        raise SetError(f"{needs}.")
    parameters = {**{name: "" for name in book.parameters}, **boxes,
                  **{name: book.parameters[name]
                     for name in book.hide if name in book.parameters}}
    parameters = {name: _filled(book.parameters.get(name, ""), text, value, name)
                  for name, text in parameters.items()}
    # Ticked, it is only ever the set's value.
    if book.tick and parameters.get(book.tick["parameter"]):
        ticked = value(book.tick["value"])
        if ticked.text is None:
            raise SetError(f"{ticked.note}.")
        parameters[book.tick["parameter"]] = ticked.text
    if "resource" in book.hide:
        resource = book.resource
    return parameters, _filled(book.resource, resource, value, None)


def unknown_parameters(book: Book, declared: Iterable[str]) -> str:
    """What is wrong if the set names parameters the runbook doesn't declare."""
    names = set(declared)
    unknown = [name for name in {**book.parameters, **book.browse} if name not in names]
    return f"unknown parameter(s): {', '.join(unknown)}" if unknown else ""


# -- what a run left ------------------------------------------------------ #


def left_by_run(
    what: str, run_id: str | None, succeeded: bool,
    trail: Callable[[], Sequence[StoredAuditRecord]],
) -> str | None:
    """$(Name.run) or $(Name.fingerprint), by `what`. Only a run that succeeded
    leaves them. The fingerprint comes from the audit trail, so it is what the
    run left, not what a file says now."""
    if run_id is None or not succeeded:
        return None
    if what == "run":
        return run_id
    for one in reversed(trail()):
        if one.record.action == "stage-completed" and one.record.artifact_digests:
            return one.record.artifact_digests[-1]
    return None


def web_address(
    trail: Sequence[StoredAuditRecord], last_stage: str,
) -> tuple[str | None, bool]:
    """The last web address the stages left, and whether the last stage left one.
    Then it is a person's turn; else the run dealt with it."""
    done = [(one.record.stage.value, one.record.after_state or "") for one in trail
            if one.record.stage and one.record.action == "stage-completed"]
    found = _WEB.findall(" ".join(after for _, after in done))
    return (found[-1] if found else None,
            any(stage == last_stage and _WEB.search(after) is not None for stage, after in done))


# -- reading a set -------------------------------------------------------- #


def _texts(problems: list[str], where: str, raw: object) -> dict[str, str]:
    """`raw` if it is an object of strings. A number would lose its exact form."""
    if raw is None:
        return {}
    if isinstance(raw, dict) and all(isinstance(value, str) for value in raw.values()):
        return dict(raw)
    problems.append(f"{where} must be names with text values, like {{\"Region\": \"westus\"}}.")
    return {}


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    names = [name for name, _ in pairs]
    twice = {name for name in names if names.count(name) > 1}
    if twice:
        raise ValueError(f"{', '.join(sorted(twice))} is there twice")
    return dict(pairs)


def _read(path: Path) -> dict[str, Any]:
    try:
        if path.is_dir():
            raise SetError(f"{path.name or path} is a folder, not a runbook set.")
        raw = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_once)
    except FileNotFoundError as error:
        raise SetError(f"There is no file {path.name}.") from error
    except (OSError, ValueError, RecursionError) as error:
        raise SetError(f"{path.name} can't be read: {error}") from error
    if not isinstance(raw, dict):
        raise SetError(f"{path.name} isn't a runbook set.")
    return raw


def load_set(path: Path) -> RunbookSet:
    """Read and check a set.

    Raises:
        SetError: Naming everything that is wrong with it.
    """
    raw = _read(path)
    folder = path.absolute().parent
    problems = [f"\"{key}\" isn't something a set has." for key in raw if key not in _SET_KEYS]
    name = raw.get("name", path.stem)
    if not isinstance(name, str) or not name.strip():
        problems.append("\"name\" must be text.")
        name = path.stem
    variables = _texts(problems, "\"variables\"", raw.get("variables"))
    environments = {}
    listed = raw.get("environments") or {}
    if isinstance(listed, dict):
        environments = {one: _texts(problems, f"Environment {one}", values)
                        for one, values in listed.items()}
    else:
        problems.append("\"environments\" must be names, each with its own values.")

    # A whole-set value doesn't count, so Prod can't quietly use Test's.
    required = raw.get("required") or []
    if not isinstance(required, list) or not all(isinstance(one, str) for one in required):
        problems.append("\"required\" must be a list of variable names.")
        required = []
    for where, values in (environments or {name: variables}).items():
        gaps = [f"$({one})" for one in required if not values.get(one, "").strip()]
        if gaps:
            problems.append(f"{where} has no {' or '.join(gaps)}.")

    known = set(variables).union(*environments.values())
    books = []
    entries = raw.get("runbooks")
    if not isinstance(entries, list) or not entries:
        problems.append("\"runbooks\" must list at least one runbook.")
        entries = []
    known |= _left_by(str(entry.get("name") or entry.get("runbook"))
                      for entry in entries if isinstance(entry, dict))
    for number, entry in enumerate(entries, start=1):
        book = _book(problems, f"Runbook {number}", entry, folder, known)
        if book is not None:
            books.append(book)
    if problems:
        raise SetError(f"{name} didn't load. {' '.join(problems)}")
    return RunbookSet(name, path, tuple(books), variables, environments)


def _book(
    problems: list[str], where: str, entry: object, folder: Path, known: set[str]
) -> Book | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("runbook"), str):
        problems.append(f"{where} must say which \"runbook\", as package.module:name.")
        return None
    problems += [f"{where}: \"inputs\" is now \"parameters\"." if key == "inputs"
                 else f"{where}: \"{key}\" isn't something a runbook in a set has."
                 for key in entry if key not in _BOOK_KEYS]
    plain = {}
    for key in ("name", "resource", "log_folder", "link"):
        plain[key] = entry.get(key) or ""
        if not isinstance(plain[key], str):
            problems.append(f"{where}: \"{key}\" must be text.")
            plain[key] = ""
    where = plain["name"] or where
    parameters = _texts(problems, f"{where}: \"parameters\"", entry.get("parameters"))
    own = _texts(problems, f"{where}: \"variables\"", entry.get("variables"))
    labels = _texts(problems, f"{where}: \"labels\"", entry.get("labels"))
    browse = _texts(problems, f"{where}: \"browse\"", entry.get("browse"))
    hide = entry.get("hide") or []
    if not isinstance(hide, list) or not all(isinstance(one, str) for one in hide):
        problems.append(f"{where}: \"hide\" must be a list of names.")
        hide = []
    problems += [f"{where} hides {one}, but doesn't give it a value."
                 for one in hide
                 if not {**parameters, "resource": plain["resource"]}.get(one, "").strip()]
    show = _texts(problems, f"{where}: \"show\"", entry.get("show"))
    if show and not {"parameter"} <= set(show) <= {"parameter", "part"}:
        problems.append(f"{where}: \"show\" takes a \"parameter\", and a \"part\" if it is JSON.")
    elif show and show["parameter"] not in (
            browse if show["parameter"] not in hide else parameters):
        problems.append(f"{where} shows {show['parameter']}, so it needs a \"browse\" folder.")
    tick = _texts(problems, f"{where}: \"tick\"", entry.get("tick"))
    if tick and (set(tick) != {"parameter", "label", "value"}
                 or not all(value.strip() for value in tick.values())):
        problems.append(f"{where}: \"tick\" needs a \"parameter\", a \"label\" and a \"value\".")
        tick = {}
    elif tick and tick["parameter"] in {*parameters, *browse, *hide}:
        problems.append(f"{where}: {tick['parameter']} is a tick box, so nothing else can set it.")
    for text in (plain["resource"], *parameters.values(), tick.get("value", "")):
        for variable in _VARIABLE.findall(text):
            if variable in known or variable in own:
                continue
            if not _NAME.fullmatch(variable):
                problems.append(f"{where}: $({variable}) isn't a variable name.")
            elif variable.rpartition(".")[2] in LEFT:  # any other can come from a variable group
                problems.append(f"{where} uses $({variable}), but no runbook here has that name.")
    return Book(
        name=plain["name"] or entry["runbook"], runbook=entry["runbook"],
        resource=plain["resource"], parameters=parameters, variables=own,
        log_folder=folder / plain["log_folder"] if plain["log_folder"] else None,
        browse={name: folder / place for name, place in browse.items()},
        show=show, tick=tick, link=plain["link"],
        labels=labels, hide=frozenset(hide))


def list_sets(folder: Path) -> list[dict[str, str]]:
    """Every set in `folder`, by name. One that can't be read is still listed."""
    found = []
    for path in folder.glob("*.json"):
        try:
            raw = _read(path)
            count = len(raw["runbooks"])
            name, note = str(raw.get("name", path.stem)), f"{count} runbook{'s' * (count != 1)}"
        except (SetError, KeyError, TypeError):
            name, note = path.stem, "can't be read"
        found.append({"pick": path.name, "name": name, "note": note})
    return sorted(found, key=lambda one: one["name"].casefold())
