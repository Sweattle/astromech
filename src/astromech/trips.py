"""One trip through a runbook set from the command line.

A trip is named by `--run-id`. Each runbook's own run is called
``<trip>-<runbook name>``, and records which trip it is part of, so
$(Plan.run) only ever means this trip's Plan. How a set is read and filled in
is in `sets.py`, which the panel uses too.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .audit import AuditReader
from .groups import GroupError, UsedGroup, check_clashes, read_library
from .runner import Runbook
from .runs import RunLog, RunRecord, RunState
from .sets import (
    Book,
    Fill,
    RunbookSet,
    SetError,
    Unfilled,
    Value,
    check_not_decided,
    fill_in,
    left_by_run,
    load_set,
    unknown_parameters,
)


class TripError(SetError):
    """The trip can't be run or found. The message says why."""


@dataclass(frozen=True)
class Step:
    """One runbook of the set, loaded."""

    book: Book
    runbook: Runbook
    names: tuple[str, ...]  # the parameters it has


@dataclass(frozen=True)
class Trip:
    set: RunbookSet
    id: str  # empty when only planning
    steps: tuple[Step, ...]

    def step(self, name: str) -> Step:
        for step in self.steps:
            if step.book.name == name:
                return step
        names = ", ".join(one.book.name for one in self.steps)
        raise TripError(f"There is no runbook called {name} in this set. It has: {names}.")

    def run_id(self, step: Step) -> str:
        return f"{self.id}-{step.book.name}"

    def find(self, runs: RunLog, step: Step) -> RunRecord | None:
        """This trip's run of a runbook, never another trip's."""
        run_id = self.run_id(step)
        record = runs.get(step.runbook.runbook_id, run_id)
        if record is not None and record.trip != self.id:
            owner = (f"belongs to trip {record.trip}" if record.trip
                     else "wasn't started from a set")
            raise TripError(f"Run {run_id} of {step.runbook.runbook_id} {owner}, so trip "
                            f"{self.id} can't use it. Use another --run-id.")
        return record


def open_trip(path: Path, trip_id: str, load: Callable[[Book], Runbook]) -> Trip:
    """Load the set and every runbook in it, and check them."""
    loaded = load_set(path)
    names = [book.name for book in loaded.books]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        raise TripError(f"Two runbooks in this set are called {', '.join(twice)}, so their "
                        "runs couldn't be told apart. Give each its own \"name\".")
    if any("|" in text for text in (trip_id, *names)):
        raise TripError("Neither --run-id nor a runbook's name can contain '|'.")
    steps = []
    for book in loaded.books:
        runbook = load(book)
        if runbook.declares_parameters:
            declared = [one.name for one in runbook.parameters]
            if problem := unknown_parameters(book, declared):
                raise TripError(f"{book.name}: {problem}")
        else:
            declared = list({**book.parameters, **book.browse})
        tick = [book.tick["parameter"]] if book.tick else []
        steps.append(Step(book, runbook, tuple(dict.fromkeys([*declared, *tick]))))
    return Trip(loaded, trip_id, tuple(steps))


def pick_environment(
    trip: Trip, records: Mapping[str, RunRecord], given: str | None, *, starting: bool,
) -> str | None:
    """The trip's environment. `starting` if some runbook still has to be filled in."""
    names = trip.set.environments
    saved = next((one.environment for one in records.values() if one.environment), None)
    listed = ", ".join(names)
    if saved is not None:
        if given is not None and given != saved:
            raise TripError(f"Trip {trip.id} began in {saved}, so it can't carry on in "
                            f"{given}. Leave --environment off, or use a new --run-id.")
        if starting and saved not in names:
            raise TripError(f"Trip {trip.id} began in {saved}, which this set no longer has. "
                            f"It has: {listed or 'no environments'}.")
        return saved
    if not names:
        if given is not None:
            raise TripError("This set has no environments, so leave --environment off.")
        return None
    if given in names:
        return given
    if given is not None:
        raise TripError(f"There is no environment called {given}. This set has: {listed}.")
    if starting:
        raise TripError(f"Say which environment with --environment. This set has: {listed}.")
    return None


def groups_for(
    loaded: RunbookSet, path: Path | None, picked: Sequence[str] | None,
) -> list[UsedGroup]:
    """The groups a trip uses: the ones `--group` picked, or else the set's own."""
    names = {book.name for book in loaded.books}
    place = loaded.path.resolve()
    if not picked:
        return read_library(path).for_set(place, names) if path is not None else []
    if path is None:
        raise GroupError("Say where the variable groups are: --groups-file "
                         "(or ASTROMECH_GROUPS_FILE).")
    library = read_library(path)
    chosen = dict.fromkeys(library.pick(word, names) for word in picked)
    used = [UsedGroup(library.groups[number].name, runbook,
                      library.groups[number].variables, number)
            for number, runbook in chosen]
    check_clashes(used, place.name)
    return used


def filler(
    trip: Trip, step: Step, environment: str | None, groups: Sequence[UsedGroup],
    runs: RunLog | None, reader: AuditReader | None,
) -> Fill:
    """Fills in a template for one runbook. With no `runs`, nothing has run."""

    def left(name: str, what: str) -> str | None:
        other = trip.step(name)
        record = trip.find(runs, other) if runs is not None else None
        if record is None:
            return None
        run_id = trip.run_id(other)
        return left_by_run(
            what, run_id, record.state is RunState.SUCCEEDED,
            lambda: reader.read_run(other.runbook.runbook_id, run_id) if reader else [])

    def value(template: str) -> Value:
        return trip.set.value(step.book, template, environment, left, groups)

    return value


def check_typed(
    trip: Trip, chosen: Sequence[Step], records: Mapping[str, RunRecord],
    typed: Mapping[str, str], resource: str | None,
) -> None:
    """Refuse what was typed, for every runbook it would go to, before any starts.

    A finished run is only skipped, so it can't refuse a value that is for
    another runbook: one that isn't finished, or that ran with exactly that."""
    unknown = [name for name in typed
               if not any(name in step.names
                          or name in getattr(records.get(step.book.name), "parameters", {})
                          for step in chosen)]
    if unknown:
        who = ("No runbook in this set has" if len(chosen) > 1
               else f"{chosen[0].book.name} doesn't have")
        raise TripError(f"{who} the parameter(s) {', '.join(unknown)}.")

    def finished(step: Step) -> bool:
        record = records.get(step.book.name)
        return record is not None and record.state is RunState.SUCCEEDED

    def for_another(name: str) -> bool:
        for step in chosen:
            record = records.get(step.book.name)
            if record is None or not finished(step):
                if name == "resource" or name in step.names:
                    return True
            elif name == "resource":
                if resource and resource.strip() == record.resource_id:
                    return True
            elif record.parameters.get(name) == typed.get(name):
                return True
        return False

    # The unfinished ones first: if one refuses, that is the one to hear about.
    for step in sorted(chosen, key=finished):
        book, record = step.book, records.get(step.book.name)
        saved = record.parameters if record is not None else {}
        mine = {name: value for name, value in typed.items()
                if name in step.names or name in saved}
        tick = book.tick.get("parameter")
        if tick in mine and mine[tick] != "yes":
            raise TripError(f"{book.name}: {tick} is a tick box. Give --parameter "
                            f"{tick}=yes, or leave it off.")
        if record is None:
            try:
                check_not_decided(book, [*mine, *(["resource"] if resource else [])])
            except SetError as error:
                raise TripError(f"{book.name}: {error}") from error
            continue
        differs = [name for name, value in mine.items()
                   if value != "" and (not saved.get(name) if name == tick
                                       else saved.get(name) != value)]
        if resource and resource.strip() != record.resource_id:
            differs.append("resource")
        if finished(step):
            differs = [name for name in differs if not for_another(name)]
        if differs:
            raise TripError(
                f"run {trip.run_id(step)} cannot carry on: {', '.join(differs)} differ from "
                "what it began with; leave them off, or use a new --run-id.")


def only_this(step: Step) -> str:
    """For a value another runbook of the set would refuse."""
    return f" To give it to this runbook alone, add --name {_quoted(step.book.name)}."


def _quoted(name: str) -> str:
    return f'"{name}"' if " " in name else name


def start_values(
    step: Step, typed: Mapping[str, str], resource: str | None, value: Fill,
    *, whole: bool,
) -> tuple[dict[str, str], str]:
    """What a new run of this runbook starts with, as the panel would start it.
    `whole` if the command is for the whole set."""
    book = step.book
    alone = only_this(step) if whole else ""
    boxes = {**{name: text for name, text in book.parameters.items() if name not in book.hide},
             **{name: text for name, text in typed.items() if name in step.names}}
    try:
        parameters, resource = fill_in(book, boxes, resource or book.resource, value)
    except Unfilled as error:
        option = "--resource" if error.name is None else f"--parameter {error.name}=<value>"
        raise TripError(f"{book.name}: {error.note}, or give {option}.{alone}") from error
    except SetError as error:
        raise TripError(f"{book.name}: {error}") from error
    if not resource.strip():
        raise TripError(f"{book.name}: Say what this run acts on: --resource.{alone}")
    return {name: text for name, text in parameters.items() if text != ""}, resource.strip()


def _entry(
    name: str, value: str | None, sources: Sequence[str] = (), missing: str | None = None,
) -> dict[str, Any]:
    return {"name": name, "value": value, "from": list(sources), "missing": missing}


def plan_values(
    trip: Trip, step: Step, record: RunRecord | None, value: Fill,
) -> list[dict[str, Any]]:
    """Each value a run of this runbook would use, and where it comes from."""
    if record is not None:
        began = [f"what run {trip.run_id(step)} began with"]
        return [_entry("resource", record.resource_id, began),
                *(_entry(name, text, began) for name, text in record.parameters.items())]
    book = step.book
    declared = {one.name: one for one in step.runbook.parameters}
    place = value(book.resource)
    if place.text is None:
        rows = [_entry("resource", None, missing=place.note)]
    elif not place.text.strip():
        rows = [_entry("resource", None, missing="Say what this run acts on: --resource")]
    else:
        rows = [_entry("resource", place.text, place.sources or ("the set",))]
    for name in step.names:
        if book.tick and name == book.tick["parameter"]:
            ticked = value(book.tick["value"])
            gives = ticked.note if ticked.text is None else f"gives {ticked.text}"
            rows.append(_entry(name, "", [f"a tick box: --parameter {name}=yes {gives}"]))
            continue
        found = value(book.parameters[name]) if name in book.parameters else None
        one = declared.get(name)
        if found is not None and found.text is None:
            rows.append(_entry(name, None, missing=found.note))
        elif found is not None and found.text:
            rows.append(_entry(name, found.text, found.sources or ("the set",)))
        elif one is not None and one.default is not None:
            rows.append(_entry(name, one.default, ["the runbook's default"]))
        elif one is not None and one.required:
            rows.append(_entry(name, None, missing="Nothing gives it, and the runbook "
                                                   f"requires it: --parameter {name}=<value>"))
        else:
            rows.append(_entry(name, "", ["left off"]))
    return rows
