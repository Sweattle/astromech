"""What is loaded in the panel: one runbook, or a set of them used in order."""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from ..groups import GroupError, Library, UsedGroup, read_library, write_library
from ..opencode import (
    DEEPSEEK, QWEN, Server, SetupError, TurnedAway, Unreachable, checked, ensure,
    read as read_setups, usual, write as write_setups,
)
from ..sets import (
    Book,
    RunbookSet,
    SetError,
    Value,
    fill_in,
    hidden_values,
    list_sets,
    load_set,
    missing,
)
from . import images
from .checks import Checks
from .crews import Crews
from .driver import Driver, Refused, new_id
from .jobs import Jobs
from .kept import Kept
from .limits import Limits
from .picture import Pictures

OpenBook = Callable[[Book], Driver]
T = TypeVar("T")

_MOST = 100_000  # characters of a file to show
# What a stage's light shows.
_LIT = ("id", "state", "gated", "asks_if_needed", "approved_by", "idle", "sent_back",
        "light", "light_says")


class Board:
    """The panel's runbooks. Each has a `Driver` of its own, so a run keeps its
    place while another runbook is showing."""

    def __init__(
        self, driver: Driver | None = None, *,
        folder: Path | None = None, open_book: OpenBook | None = None,
        groups: Path | None = None, crews: Path | None = None, jobs: Path | None = None,
        providers: Path | None = None,
    ) -> None:
        """Either `driver`, for one runbook, or `open_book`, for sets. `folder`
        is where the picker looks for sets, `groups` the variable groups' file, and
        `crews` the file for the models picked for each droid, and `jobs` the file
        that remembers each set's newest job. `providers` is the file for the droids'
        OpenCode setups."""
        self._drivers: Sequence[Driver] = [driver] if driver is not None else []
        self._folder = folder
        self._open_book = open_book
        self._set: RunbookSet | None = None
        self._at = 0
        self._environment: str | None = None
        self._done: set[str] = set()  # finished runs the panel has moved on from
        self._page = 0  # changes when the page has to be drawn again
        self._groups_file = groups
        self._library = Library()
        self._version = 0  # changes when the variable groups do
        self._broken = ""  # why the groups can't be read, while no set is loaded
        self._lock = threading.RLock()
        self.pictures = Pictures()
        self.limits = Limits()
        self._checks = Checks()
        self._models = Kept()
        self._crews = Crews(crews)
        self._providers = providers
        self._jobs = Jobs(jobs)
        self._job = ""  # the trip that New job began, if it has been pressed for this set
        self._path: Path | None = None  # the loaded set's file

    @property
    def driver(self) -> Driver:
        """The runbook that is showing."""
        if not self._drivers:
            raise Refused("Pick a runbook set first.")
        return self._drivers[self._at]

    # -- choosing ------------------------------------------------------- #

    def load(
        self, path: Path, given: Mapping[str, str] | None = None, resource: str | None = None,
    ) -> None:
        """Load a set. If anything is wrong with it, what was loaded stays.
        `given` and `resource` beat what the set says."""
        with self._lock:
            if self._open_book is None:
                raise Refused("This panel was opened for one runbook.")
            if any(driver.now()["state"] == "running" for driver in self._drivers):
                raise Refused("A run is going. Pause it or let it finish first.")
            try:
                loaded = load_set(path)
                drivers = [self._open_book(book) for book in loaded.books]
            except SetError as error:
                raise Refused(str(error)) from error
            unused = dict(given or {})
            books = []
            for book, driver in zip(loaded.books, drivers):
                names = {field["name"] for field in driver.about()["fields"]}
                mine = {name: value for name, value in (given or {}).items() if name in names}
                unused = {name: value for name, value in unused.items() if name not in mine}
                books.append(replace(book, parameters={**book.parameters, **mine},
                                     resource=resource or book.resource))
            if unused:
                raise Refused(f"No runbook in this set has the parameter(s) {', '.join(unused)}.")
            self._set, self._drivers = replace(loaded, books=tuple(books)), drivers
            self._at, self._environment = 0, None
            self._page += 1
            self._path = path.absolute()
            self._job, away = self._jobs.of(self._path)
            for book, driver in zip(loaded.books, drivers):
                driver.away = away.get(book.name)
            self._pick_up()

    def new_job(self, page: int) -> None:
        """Put every runbook's run away and go back to the first one. The runs stay."""
        with self._lock:
            self._check_page(page)
            if self._set is None or self._path is None:
                raise Refused("A new job is for a runbook set.")
            if any(driver.now()["state"] == "running" for driver in self._drivers):
                raise Refused("A run is going. Pause it or let it finish first.")
            away = {book.name: newest for book, driver in zip(self._set.books, self._drivers)
                    if (newest := driver.put_away()) is not None}
            self._job, self._at, self._environment = new_id(), 0, None
            self._done.clear()
            self._page += 1
            self._jobs.keep(self._path, self._job, away)

    def _pick_up(self) -> None:
        """Go on from where the set was when the panel closed. Runs of another job are
        left alone, and so are all of them once the last runbook has finished."""
        assert self._set is not None
        if self._set.environments:
            return  # which environment a run was for isn't known
        try:
            self._read_groups()
        except Refused:
            return  # the page says what is wrong with them
        found: dict[int, tuple[str, bool]] = {}  # its run, and whether that finished
        for at, driver in enumerate(self._drivers):
            status = driver.newest_run()
            if status is not None and self._is_ours(at, status):
                run_id = str(status["run"]["run_id"])
                if run_id not in {run for run, _ in found.values()}:
                    found[at] = run_id, status["outcome"] == "succeeded"
        if not found or found.get(len(self._drivers) - 1, ("", False))[1]:
            return
        for at, (run_id, finished) in found.items():
            self._drivers[at].pick_up(run_id)
            if finished:
                self._done.add(run_id)  # so it doesn't start the next runbook again
        self._at = next((at for at, (_, finished) in found.items() if not finished),
                        max(found) + 1)

    def _is_ours(self, at: int, status: Mapping[str, Any]) -> bool:
        """Whether a run is what this set would start now, by what the set decides. That
        holds the run before it too, if a value comes from there."""
        assert self._set is not None
        ran = {**status["run"]["parameters"], "resource": status["resource_id"]}
        book = self._set.books[at]
        decided = {**self._hidden(at), "resource": self._value(book.resource, at)}
        return all(value.text is not None and value.text == ran.get(name, "")
                   for name, value in decided.items())

    def pick(self, name: str) -> None:
        """Load a set from the folder, by its file's name."""
        if self._folder is None or name not in {one["pick"] for one in self.sets()["things"]}:
            raise Refused("That set isn't in the folder any more.")
        self.load(self._folder / name)

    def choose(self, page: int, at: int) -> None:
        """Show another runbook of the set."""
        with self._lock:
            self._check_page(page)
            if not 0 <= at < len(self._drivers):
                raise Refused("There is no such runbook in this set.")
            self._at = at
            self._page += 1

    def use(self, page: int, environment: str) -> None:
        """Pick the environment. It can't change while the set has a run."""
        with self._lock:
            self._check_page(page)
            if self._set is None or environment not in self._set.environments:
                raise Refused("There is no such environment in this set.")
            if self._locked():
                raise Refused(f"This set has a run in {self._environment}. "
                              "Choose New run on each runbook, then pick again.")
            self._environment = environment
            self._page += 1

    def start(self, page: int, parameters: Mapping[str, str], resource: str) -> None:
        """Start a run. An empty box gets its variable's value back."""
        with self._lock:
            self._read_groups()  # what the page showed is what the run gets
            self._check_page(page)
            driver = self.driver
            if self._set is not None:
                if self._set.environments and self._environment is None:
                    raise Refused(f"Pick {' or '.join(self._set.environments)} first.")
                book = self._set.books[self._at]
                try:
                    parameters, resource = fill_in(book, parameters, resource, self._value)
                except SetError as error:
                    raise Refused(str(error)) from error
            driver.start(parameters, resource, (self._job, self._set.books[self._at].name)
                         if self._set is not None and self._job else None)
            # What comes after it hasn't been done for this job yet, so its lights go out.
            for later in self._drivers[self._at + 1:]:
                last = later.now()
                if last["state"] == "succeeded":
                    later.new(last["run_id"])

    def _value(self, template: str, at: int | None = None) -> Value:
        """Filled in for the runbook at `at`, or else the one that is showing."""
        assert self._set is not None
        at = self._at if at is None else at
        names = [book.name for book in self._set.books]
        # Which environment an earlier run was for isn't known, so it can't be used.
        earlier = not self._set.environments

        def left(name: str, what: str) -> str | None:
            driver = self._drivers[names.index(name)]
            find = driver.last_finished if what == "run" else driver.last_fingerprint
            return find(earlier=earlier)

        return self._set.value(self._set.books[at], template, self._environment,
                               left, self._groups())

    def _hidden(self, at: int | None = None) -> dict[str, Value]:
        """What the set decides, so it gets no box."""
        if self._set is None:
            return {}
        at = self._at if at is None else at
        return hidden_values(self._set.books[at], lambda text: self._value(text, at))

    def _locked(self) -> bool:
        return any(driver.now()["run_id"] is not None for driver in self._drivers)

    def _check_page(self, page: int) -> None:
        if page != self._page:
            raise Refused("The panel has moved on. Look again.")

    # -- variable groups ------------------------------------------------ #

    def _keeps_groups(self) -> bool:
        """A panel for sets, with somewhere to keep groups."""
        return self._groups_file is not None and self._open_book is not None

    def _read_groups(self) -> None:
        """Another panel may have changed them. With no set loaded, a file that
        can't be read is only said, so a set can still be picked."""
        if self._groups_file is None or not self._keeps_groups():
            return
        try:
            library = read_library(self._groups_file)
        except GroupError as error:
            if self._set is not None:
                raise Refused(str(error)) from error
            if str(error) != self._broken:
                self._broken, self._library = str(error), Library()
                self._version += 1
                self._page += 1
            return
        if library != self._library or self._broken:
            self._broken = ""
            self._library = library
            self._version += 1
            self._page += 1

    def _set_file(self) -> Path:
        if self._set is None or self._groups_file is None:
            raise Refused("Pick a runbook set first.")
        return self._set.path.resolve()

    def _groups(self) -> list[UsedGroup]:
        """The groups this set uses. One for a runbook it no longer has counts for nothing."""
        if self._set is None or self._groups_file is None:
            return []
        names = {book.name for book in self._set.books}
        return self._library.for_set(self._set_file(), names)

    def _write_groups(self, library: Library) -> None:
        assert self._groups_file is not None
        write_library(self._groups_file, library)
        self._read_groups()

    def save_group(
        self, version: int, old: int | None, name: str, variables: Sequence[tuple[str, str]],
        image: Mapping[str, Any] | None = None, use: Mapping[str, Any] | None = None,
    ) -> dict[str, int]:
        """Add a group, or change the one with the ID `old`. All of it or none of it.

        `image` is {"data": base64}, {"copy": another group's ID} or {"remove": True}.
        `use` says what it is for in the set the page showed: {"set": its file,
        "used": bool, "runbook": name or None}. Without either, that stays."""
        with self._lock:
            groups_file = self._check_version(version)
            written = ""
            try:
                library = self._library.changed(old, name, variables)
                number = self._library.next_id if old is None else old
                if use is not None:
                    place = self._set_file()
                    if use["set"] != str(place):
                        raise Refused("The panel has moved on. Look again.")
                    library = self._for_set(library, place, number, use["used"], use["runbook"])
                library.checked()
                data = None
                if image is not None and "data" in image:
                    data = images.decode(image["data"])
                elif image is not None and "copy" in image:
                    source = self._library.groups.get(image["copy"])
                    if source is not None:  # one that can't be read isn't copied
                        found = images.read(groups_file, image["copy"], source.image)
                        data = found[1] if found else None
                if data is not None:
                    written = images.write(groups_file, number, data)
                if image is not None:
                    library = library.with_image(number, written)
                try:
                    self._write_groups(library)
                except BaseException:
                    if written:  # nothing says it is there
                        kept = self._library.groups.get(number)
                        images.remove(groups_file, number, kept.image if kept else "")
                    raise
            except GroupError as error:
                raise Refused(str(error)) from error
            if image is not None:
                images.remove(groups_file, number, written)
            return {"id": number}

    def delete_group(self, version: int, number: int) -> None:
        with self._lock:
            groups_file = self._check_version(version)
            try:
                self._write_groups(self._library.delete(number))
            except GroupError as error:
                raise Refused(str(error)) from error
            images.remove(groups_file, number)

    def use_group(self, page: int, number: int, used: bool, runbook: str | None) -> None:
        """Say what a group is for in this set: one runbook, everything or nothing."""
        with self._lock:
            place = self._set_file()
            self._read_groups()
            self._check_page(page)
            try:
                library = self._for_set(self._library, place, number, used, runbook)
                self._write_groups(library.checked())
            except GroupError as error:
                raise Refused(str(error)) from error

    def _for_set(
        self, library: Library, place: Path, number: int, used: bool, runbook: str | None,
    ) -> Library:
        """The library with the group's use in the loaded set changed, not yet checked."""
        assert self._set is not None

        def unlocked() -> None:
            if self._locked():
                raise Refused("This set has a run. Choose New run on each runbook, "
                              "then change its groups.")

        return library.set_use(place, number, used, runbook,
                               {book.name for book in self._set.books}, unlocked)

    def _check_version(self, version: int) -> Path:
        """The groups file, if the page saw what is in it now."""
        if self._groups_file is None or not self._keeps_groups():
            raise Refused("Pick a runbook set first.")
        self._read_groups()
        if self._broken:
            raise Refused(self._broken)
        if version != self._version:
            raise Refused("The variable groups were changed somewhere else. "
                          "Go back to the list and open it again.")
        return self._groups_file

    def image(self, number: int) -> dict[str, str | None]:
        """A group's image as a data: address, or None if it has none that works."""
        with self._lock:
            if self._groups_file is None or not self._keeps_groups():
                raise Refused("Pick a runbook set first.")
            self._read_groups()
            group = self._library.groups.get(number)
            found = images.read(self._groups_file, number, group.image) if group else None
        if found is None:
            return {"image": None}
        return {"image": f"data:{found[0]};base64,{base64.b64encode(found[1]).decode()}"}

    def _shown_groups(self) -> dict[str, Any]:
        """Every group for the library, and what the loaded set does with them."""
        library = self._library
        used = {group.id: group for group in self._groups()}
        return {
            "version": self._version, "error": self._broken,
            "set": str(self._set.path.resolve()) if self._set else None,
            "unset": self._set.unset(list(used.values())) if self._set else [],
            "all": [{
                "id": number, "name": group.name, "variables": dict(group.variables),
                "image": group.image, "copy": library.copy_name(number),
                "used": number in used,
                "runbook": used[number].runbook if number in used else None,
                "uses": [{"file": place, "runbook": links[number]}
                         for place, links in sorted(library.used.items()) if number in links],
            } for number, group in sorted(library.groups.items(),
                                          key=lambda one: one[1].name.casefold())],
        }

    # -- what the page shows -------------------------------------------- #

    def about(self) -> dict[str, Any]:
        """The runbook that is showing, with its boxes filled in."""
        with self._lock:
            self._read_groups()
            shown: dict[str, Any] = {
                "page": self._page, "set": None, "can_pick": self._folder is not None,
                "runbook": None, "fields": [], "lists_parameters": True, "resource": "",
                "resource_note": "", "resource_by_variable": False,
                "resource_hidden": False, "show": None, "tick": None, "user": "",
                "labels": {}, "groups": None, "droids": None,
            }
            if self._keeps_groups():
                shown["groups"] = self._shown_groups()
            if not self._drivers:
                return shown
            shown |= self.driver.about()
            if droids := self._of_droids(Driver.droids):
                shown["droids"] = {**droids, "choices": self._with_setups(droids["choices"]),
                                   "kept": self._crews.all()}
            if self._set is None:
                return shown
            book = self._set.books[self._at]
            if shown["droids"] and "crew" in book.hide and self.driver.now()["parameters"] is None:
                # It has no box to say so. Once a run has its records, its own counts.
                shown["droids"]["crew"] = self._value(book.parameters["crew"]).text or ""
            shown["fields"] = [field for field in shown["fields"]
                               if field["name"] not in {*book.hide, book.tick.get("parameter")}]
            for field in shown["fields"]:
                field |= {"note": "", "by_variable": False}
                if field["name"] in book.parameters:
                    value = self._value(book.parameters[field["name"]])
                    field |= {"value": value.text or "", "note": value.note,
                              "by_variable": value.by_variable}
                field["browse"] = field["name"] in book.browse
            place = self._value(book.resource)
            return {
                **shown, "resource": place.text or "", "resource_note": place.note,
                "resource_by_variable": place.by_variable,
                "resource_hidden": "resource" in book.hide, "labels": dict(book.labels),
                "tick": {name: book.tick[name] for name in ("parameter", "label")}
                if book.tick else None,
                "show": {"parameter": book.show["parameter"],
                         "name": book.show.get("part", book.show["parameter"])}
                if book.show else None,
                "set": {
                    "name": self._set.name, "at": self._at,
                    "runbooks": [one.name for one in self._set.books],
                    "environments": list(self._set.environments),
                },
            }

    def _of_droids(self, asked: Callable[[Driver], T | None]) -> T | None:
        """What the runbook with the droids says. A later runbook shows what the one before
        it picked, so it is this one or the nearest before it, or else any."""
        with self._lock:
            order = [*reversed(self._drivers[:self._at + 1]), *self._drivers]
        return next((said for driver in order if (said := asked(driver)) is not None), None)

    def checks(self, ask: bool) -> dict[str, Any]:
        """What stops each droid the page shows, as far as is known. `ask` finds out again."""
        return self._checks.of(self._of_droids(Driver.checks) or {}, ask)

    def models(self, name: str) -> dict[str, Any]:
        """The models this droid could use. An empty list means nobody knows."""
        find_out = (self._of_droids(Driver.models) or {}).get(name)
        return {"models": [asdict(model) for model in self._models.of(name, find_out)]
                if find_out else []}

    def keep_crew(self, droid: str, crew: str) -> None:
        """The models picked for this droid, for the next time the panel opens."""
        self._crews.keep(droid, crew)

    # -- the droids' OpenCode setups ------------------------------------ #

    def droid_setups(self) -> dict[str, Any]:
        """What the Droid setup holds, for the page to show. A key or a password is only
        said to be there, never shown. A file that can't be read is said, over the usual."""
        with self._lock:
            if self._providers is None:
                raise Refused("This panel has nowhere to keep droid setups.")
            try:
                kept, trouble = read_setups(self._providers), ""
            except SetupError as error:
                kept, trouble = read_setups(None), str(error)
            server = kept["server"]
            return {"trouble": trouble,
                    "server": {"url": server["url"], "password_set": bool(server["password"])},
                    "providers": {droid: {"endpoint": one["endpoint"],
                                          "key_set": bool(one["key"]), "model": one["model"]}
                                  for droid, one in kept["providers"].items()}}

    def set_droid_setups(self, given: Mapping[str, Any]) -> dict[str, str]:
        """Keep what the Droid setup's press gave, and tell the OpenCode server about each
        droid that has an endpoint. The file is kept even when the server can't be told, so
        the press says what happened rather than losing the values. A run reads the file at
        each call, so it can't change while one is going."""
        with self._lock:
            if self._providers is None:
                raise Refused("This panel has nowhere to keep droid setups.")
            if any(driver.now()["state"] == "running" for driver in self._drivers):
                raise Refused("A run is going, and it uses these setups. "
                              "Save them when it has stopped.")
            try:
                current: Mapping[str, Any] | None = read_setups(self._providers)
            except SetupError:
                current = None  # what is kept can't be read; the press replaces it
            try:
                kept = checked(given, current)
            except SetupError as error:
                raise Refused(str(error)) from error
            write_setups(self._providers, kept)
        # The server can take seconds, and the page needs the lock to show anything.
        server = Server(str(kept["server"]["url"]), str(kept["server"]["password"]))
        told: list[str] = []
        for droid in (QWEN, DEEPSEEK):
            try:
                ensure(server, droid, kept)
            except (SetupError, Unreachable, TurnedAway) as error:
                told.append(f"{droid}: {error}")
            self._models.forget(droid)  # it may have others now
        return {"message": ("Kept, but the OpenCode server wasn't told. "
                            + "; ".join(told)) if told else ""}

    def _with_setups(self, choices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The droids for the page, where Qwen's and DeepSeek's usual model is the one that
        their setup gives. The runbook reads the same file when it picks its crew."""
        if self._providers is None:
            return choices
        try:
            setups = read_setups(self._providers)
        except SetupError:
            return choices  # the droid's own check says so
        shown = []
        for choice in choices:
            model = usual(choice["value"], setups) if choice["value"] in (QWEN, DEEPSEEK) else ""
            if model and any(role["model"] != model for role in choice.get("crew") or ()):
                crew = [{**role, "model": model} for role in choice["crew"]]
                rows = [[role["name"], model, f"{role['effort']} effort"] for role in crew]
                choice = {**choice, "crew": crew, "details": {**choice["details"], "rows": rows}}
            shown.append(choice)
        return shown

    def test_droid_setups(self, droid: str) -> dict[str, str]:
        """What the kept setups say of this droid, asked now: the runbook's own check, not
        the answer kept from last time. It never waits long: a check that can't tell says
        so, rather than guessing it works."""
        check = (self._of_droids(Driver.checks) or {}).get(droid)
        if check is None:
            raise Refused(f"There is no droid called {droid} to test.")
        try:
            problem = check()
        except Exception as error:  # noqa: BLE001 - the button says what it couldn't tell
            problem = f"the check couldn't be made: {error}"
        return {"problem": problem if isinstance(problem, str) else ""}

    def _usage(self, at: int, running: bool) -> dict[str, Any] | None:
        """The tokens this job has used. Before the runbook at `at` has a run, that is
        what the ones before it used, or else what the last job did, up to its end."""
        if running:
            return self._drivers[at].usage()
        for driver in reversed(self._drivers[:at]):
            usage = driver.usage()
            if usage is not None and not usage["last"]:
                return usage
        every = [usage for driver in self._drivers if (usage := driver.usage())]
        return max(every, key=lambda usage: float(usage["written"]), default=None)

    def now(self) -> dict[str, Any]:
        """Where the runbook that is showing has got to, and the others' stages."""
        with self._lock:
            self._read_groups()
            page, environment, at = self._page, self._environment, self._at
            drivers = self._drivers
            hidden = self._hidden()
            label = self._set.books[at].link if self._set else ""
        needs = missing(hidden)
        values = {name: value.text or value.note for name, value in hidden.items()}
        if not drivers:
            now: dict[str, Any] = {
                "run_id": None, "state": "empty", "message": None, "stage": None, "stages": [],
                "resource": None, "parameters": None, "buttons": [], "command": None,
                "for_approval": None, "worked": 0, "since": None,
            }
            every = [now]
        else:
            every = [driver.now() for driver in drivers]
            now = dict(every[at])
            self._move_on(page, every)
        if now["run_id"] is not None:
            needs = ""
            ran = {**(now["parameters"] or {}), "resource": now["resource"]}
            values = {name: ran.get(name) or "" for name in values}
        elif needs:
            now = {**now, "buttons": []}
        left, your_turn = now.pop("left", None), now.pop("your_turn", False)
        link = ({"name": label, "url": left, "your_turn": your_turn,
                 "picture": self.pictures.state(left)}
                if label and left else None)
        usage = self._usage(at, now["run_id"] is not None) if drivers else None
        return {**now, "link": link, "needs": needs, "hidden": values, "page": page,
                "usage": usage,
                "environment": environment,
                "locked": any(one["run_id"] is not None for one in every),
                "boards": [{"state": one["state"], "stage": one["stage"],
                            "stages": [{key: stage.get(key) for key in _LIT}
                                       for stage in one["stages"]]} for one in every]}

    def _move_on(self, page: int, every: Sequence[Mapping[str, Any]]) -> None:
        """When a run finishes, start the next runbook and show it. It only waits
        for a person if a box is empty or that runbook has a run to deal with."""
        with self._lock:
            if page != self._page:
                return
            new = [at for at, one in enumerate(every)
                   if one["state"] == "succeeded" and one["run_id"] not in self._done]
            self._done.update(every[at]["run_id"] for at in new)
            if not new or new[-1] + 1 == len(every):
                return
            assert self._set is not None
            if self._set.books[new[-1]].link and every[new[-1]]["your_turn"]:
                return  # it left something for a person to do
            after = every[new[-1] + 1]
            try:
                if after["state"] == "succeeded":  # from last time round
                    self._drivers[new[-1] + 1].new(after["run_id"])
                elif after["run_id"] is not None:
                    return
                self._at = new[-1] + 1
                self._page += 1
                about = self.about()
                given = self._set.books[self._at].parameters
                needed = [box["value"] for box in about["fields"] if box["required"]
                          or (box["name"] in given and not about["lists_parameters"])]
                if not about["resource_hidden"]:
                    needed.append(about["resource"])
                if all(value.strip() for value in needed):
                    values = {box["name"]: box["value"] for box in about["fields"]}
                    if about["droids"] and values.get("crew") == "":  # as the page fills it
                        with_crew = {choice["value"] for choice in about["droids"]["choices"]
                                     if choice["crew"]}
                        if values.get("models") in with_crew:
                            values["crew"] = about["droids"]["kept"].get(values["models"], "")
                    self.start(self._page, values, about["resource"])
            except Refused:
                pass  # Run is there to press, and says what is wrong

    def lines(self, log_name: str, after: tuple[int, int]) -> dict[str, Any]:
        if not self._drivers:
            return {"log": "", "lines": [], "after": (0, 0), "restarted": log_name != ""}
        return self.driver.lines(log_name, after)

    def trace_log(self) -> Path | None:
        return self._drivers[self._at].trace_log() if self._drivers else None

    # -- the picker ----------------------------------------------------- #

    def sets(self) -> dict[str, Any]:
        """The sets there are to pick from."""
        if self._folder is None:
            raise Refused("This panel was opened for one runbook.")
        if not self._folder.is_dir():
            raise Refused(f"There is no folder {self._folder}.")
        return {"folder": str(self._folder), "things": list_sets(self._folder)}

    def shown(self, typed: str) -> dict[str, str]:
        """The text the set says to show, such as the request a run works from.
        `typed` is what its box holds. Once there is a run, its own parameter counts."""
        with self._lock:
            book = self._set.books[self._at] if self._set else None
            if book is None or not book.show:
                return {"text": ""}
            name = book.show["parameter"]
            now = self.driver.now()
            if now["run_id"] is not None:
                place = (now["parameters"] or {}).get(name, "")
            elif name in book.hide:
                place = self._value(book.parameters[name]).text or ""
            else:
                place = typed
        path = Path(place.strip())
        if name in book.browse and path.resolve().parent != book.browse[name].resolve():
            return {"text": ""}  # the page may not read files from just anywhere
        try:
            text: Any = path.read_text(encoding="utf-8-sig", errors="replace")
            if "part" in book.show:
                text = json.loads(text)[book.show["part"]]
        except (OSError, ValueError, KeyError, TypeError):
            text = ""  # the run itself says what is wrong with the file
        return {"text": text[:_MOST] if isinstance(text, str) else ""}

    def files(self, name: str) -> dict[str, Any]:
        """The files a parameter can be, newest first."""
        with self._lock:
            folder = self._set.books[self._at].browse.get(name) if self._set else None
        if folder is None:
            raise Refused(f"There are no files to pick for {name}.")
        try:
            files = sorted(((path.stat().st_mtime, path) for path in folder.iterdir()
                            if path.is_file()), reverse=True)
        except OSError as error:
            raise Refused(f"{folder} can't be read: {error.strerror}") from error
        return {"folder": str(folder.resolve()), "things": [
            {"pick": str(path.resolve()), "name": path.name,
             "note": f"{datetime.fromtimestamp(when):%d %b %Y, %H:%M}"} for when, path in files]}
