"""Droids that work through any endpoint that speaks the OpenAI chat completions API, and how
each one is connected: an endpoint, a key if it needs one, and a model.

`DROIDS` is the only list of them. They differ in name and looks alone: a new one is a line
there, a picture in the panel and its name in the panel's `limits.py`. None of them comes
with a model, as nobody knows which ones a person has. The endpoint is asked, and if it won't
say, their names are typed.

How to sign in is all in `Endpoint.login`. A key is the only way there is so far.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from astromech import __version__
from astromech.connections import NotKept, keep, kept
from astromech.models import Box, Link, Model

from .modellist import EFFORTS


@dataclass(frozen=True)
class Droid:
    """What there is to know about one of them. `family` is in the names of its models, and
    picks them out of a long list. `endpoint` is its maker's own, to start from."""

    value: str
    badge: str
    title: str
    maker: str
    family: str
    endpoint: str = ""


DROIDS = {droid.value: droid for droid in (
    Droid("Qwen", "QW-3N", "Qwen", "Alibaba", "qwen"),
    Droid("DeepSeek", "DP-S3k", "DeepSeek", "DeepSeek", "deepseek", "https://api.deepseek.com"),
)}

_QUICK = 10  # seconds for a question that is only looked at
_LONG = 20  # models. A longer list is some shop's, so only the droid's own are shown
_URL = re.compile(r"https?://[^\s/?#]+[^\s?#]*")
# What servers call the most a model can read at once. There is no standard for it.
_SIZES = ("context_length", "max_model_len", "max_context_length", "context_window")
_META_SIZES = ("n_ctx", "n_ctx_train")
_CHAT = "chat-completions"  # the API used here, for a service that says which each model has


class LinkError(Exception):
    """Something between here and the model isn't right. It says what, and what to do."""


class NoList(LinkError):
    """The endpoint doesn't say which models it has, so they have to be typed."""


@dataclass(frozen=True)
class Known:
    """What is known of a model. 0 is a size nobody gave: how many tokens it can read."""

    size: int = 0
    efforts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Found:
    """What came of asking an endpoint for its models: those to pick from, and how many it
    has that were left out, so nobody has to wonder where they went."""

    models: dict[str, Known]
    unusable: int = 0  # they are only there under some other API
    others: int = 0  # not of the droid's family, in a long list


@dataclass(frozen=True)
class Endpoint:
    """Where a droid's models are, and how to sign in there."""

    url: str
    key: str = field(default="", repr=False)

    @property
    def login(self) -> dict[str, str]:
        """The headers that say who is asking. Some services turn away a program that gives
        no name of its own, before they look at the key."""
        name = {"User-Agent": f"Astromech/{__version__}"}
        return {**name, "Authorization": f"Bearer {self.key}"} if self.key else name

    def listed(self) -> Found:
        """The models it says it has. Asking uses no tokens. The names are standard, and the
        rest is there if it says."""
        request = urllib.request.Request(f"{self.url}/models", headers={"Accept": "application/json"})
        for name, value in self.login.items():  # it isn't sent on, if we are sent elsewhere
            request.add_unredirected_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=_QUICK) as answer:
                said = json.loads(answer.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise LinkError(f"The endpoint {'refused the key' if self.key else 'wants a key'}."
                                ) from error
            if error.code == 403:  # it may be the key, or this address, or this program
                said = " ".join(error.read().decode("utf-8", "replace").split())[:120]
                raise LinkError(f"The endpoint turned this away (403{said and f': {said}'})."
                                ) from error
            raise NoList(f"The endpoint answered {error.code} when asked for its models. Check the "
                         "address, or type the models' names.") from error
        except (OSError, http.client.HTTPException) as error:
            raise LinkError(f"Nothing answers at {self.url}. Is it running?") from error
        except ValueError as error:  # not JSON, or an address with a bad port
            raise NoList("The endpoint didn't answer with a list of models. Check the address, or "
                         "type the models' names.") from error
        every = said.get("data") if isinstance(said, dict) else None
        named = {str(one["id"]): one for one in every if isinstance(one, dict) and one.get("id")
                 } if isinstance(every, list) else {}
        models = {name: Known(_size(one), _efforts(one))
                  for name, one in named.items() if _can_chat(one)}
        if not models:
            raise NoList("The endpoint doesn't say which models it has. Type their names.")
        return Found(models, len(named) - len(models))


def _part(of: object, name: str) -> dict[str, Any]:
    found = of.get(name) if isinstance(of, dict) else None
    return found if isinstance(found, dict) else {}


def _can_chat(model: Mapping[str, Any]) -> bool:
    """Whether it can be used here. Most say nothing of it, so only a clear no counts."""
    return _CHAT in model["api"] if isinstance(model.get("api"), dict) else True


def _size(model: Mapping[str, Any]) -> int:
    sizes = [*(model.get(name) for name in _SIZES), _part(model, "limit").get("context"),
             *(_part(model, "meta").get(name) for name in _META_SIZES)]
    return next((size for size in sizes if type(size) is int and size > 0), 0)


def _efforts(model: Mapping[str, Any]) -> tuple[str, ...]:
    given = (_part(model, "reasoning").get("supported_efforts")
             or _part(_part(model, "capabilities"), "reasoning").get("effort"))
    return tuple(effort for effort in EFFORTS if isinstance(given, list) and effort in given)


# -- one droid's connection ----------------------------------------------------- #

@dataclass(frozen=True)
class EndpointLink:
    """A droid's `Connection`: what the panel shows of it, and what its keys do.

    It keeps the endpoint, the key, the chosen model, and what was typed about the models:
    `names`, and `size` and `efforts` for those that nobody gives them for."""

    droid: Droid

    def usual(self) -> str:
        try:
            return str(kept(self.droid.value).get("model") or "")
        except NotKept:
            return ""

    def reach(self) -> tuple[Endpoint, dict[str, Known]]:
        """Its endpoint and the models there.

        Raises:
            LinkError: It isn't connected, or the endpoint isn't right.
        """
        try:
            mine = kept(self.droid.value)
        except NotKept as error:
            raise LinkError(str(error)) from error
        if not mine.get("endpoint"):
            raise LinkError("Give it an endpoint, and press Connect.")
        endpoint = Endpoint(str(mine["endpoint"]), str(mine.get("key") or ""))
        return endpoint, self._look(endpoint, mine).models

    def show(self) -> Link:
        return self._link()

    def connect(self, given: Mapping[str, str]) -> Link:
        """Take on what was typed. If something is wrong, what was kept stands."""
        try:
            before = kept(self.droid.value)
            url = given.get("endpoint", "").strip().rstrip("/")
            if not _URL.fullmatch(url):
                raise LinkError("The endpoint should look like http://localhost:1234/v1.")
            # One key is never sent to another endpoint.
            same = str(before.get("key") or "") if before.get("endpoint") == url else ""
            mine: dict[str, Any] = {"endpoint": url, "key": given.get("key") or same,
                                    "names": _listed(given.get("names", "")),
                                    "size": _whole(given.get("size", "")),
                                    "efforts": _known_efforts(given.get("efforts", ""))}
            models = self._look(Endpoint(url, mine["key"]), mine).models
            usual = str(before.get("model") or "")
            mine["model"] = (usual if usual in models
                             else next(iter(models)) if len(models) == 1 else "")
            keep({self.droid.value: mine})
        except (LinkError, NotKept) as error:
            return self._link(str(error), ask_names=isinstance(error, NoList))
        return self._link()

    def choose(self, model: str) -> Link:
        try:
            if model not in self.reach()[1]:
                raise LinkError(f"There is no model called {model} there any more.")
            keep({self.droid.value: {**kept(self.droid.value), "model": model}})
        except (LinkError, NotKept) as error:
            return self._link(str(error))
        return self._link()

    def _look(self, endpoint: Endpoint, mine: Mapping[str, Any]) -> Found:
        """The endpoint's own models and those that were typed."""
        names, size = list(mine.get("names") or []), int(mine.get("size") or 0)
        efforts = tuple(mine.get("efforts") or ())
        try:
            found = endpoint.listed()
        except NoList:
            if not names:
                raise
            found = Found({})
        models = found.models
        if len(models) > _LONG:
            models = {name: one for name, one in models.items()
                      if self.droid.family in name.lower()} or models
        return Found({name: Known(one.size or size, one.efforts or efforts) for name, one in
                      {**dict.fromkeys(names, Known()), **models}.items()},
                     found.unusable, len(found.models) - len(models))

    def _link(self, problem: str = "", ask_names: bool = False) -> Link:
        """Where it has got to. `problem` is what stopped the last press."""
        try:
            mine = kept(self.droid.value)
        except NotKept as error:
            mine, problem = {}, problem or str(error)
        found = Found({})
        try:
            if not mine.get("endpoint"):
                raise LinkError("Give it an endpoint, and press Connect.")
            found = self._look(Endpoint(str(mine["endpoint"]), str(mine.get("key") or "")), mine)
        except LinkError as error:
            problem = problem or str(error)
            ask_names = ask_names or isinstance(error, NoList)
        models, usual = found.models, str(mine.get("model") or "")
        unsized = usual in models and not models[usual].size
        boxes = [Box("endpoint", "Endpoint", str(mine.get("endpoint") or self.droid.endpoint),
                     hint="Such as http://localhost:11434/v1"),
                 Box("key", "Key", secret=True, kept=bool(mine.get("key")),
                     hint="Only if it needs one")]
        if ask_names or mine.get("names"):
            boxes.append(Box("names", "Model names", ", ".join(mine.get("names") or []),
                             hint="With a comma between them"))
        if ask_names or unsized or mine.get("size"):
            boxes.append(Box("size", "Context size", str(mine.get("size") or ""),
                             hint="How many tokens it can read at once"))

        if ask_names or mine.get("efforts") or (usual in models and not models[usual].efforts):
            boxes.append(Box("efforts", "Efforts", ", ".join(mine.get("efforts") or []),
                             hint="If it has any, such as low, high"))

        on = usual in models and not problem
        if problem:
            brief, says = "Not connected", problem
        elif on:
            brief, says = "Connected", f"Connected. {_count(models)} to pick from.{self._left_out(found)}"
            if unsized:
                says += (" Nothing says how much this one can read at once, so a long job "
                         "could run out of room.")
        else:
            gone = f"{usual} isn't there any more. " if usual else ""
            pick = f"Pick one of its {_count(models)}." if len(models) > 1 else (
                f"It has {next(iter(models))} now. Pick that to use it.")
            brief, says = "Pick a model", f"{gone}{pick}{self._left_out(found)}"
        shown = {} if problem else models  # what is there is only sure when nothing is wrong
        return Link(on, brief, says, tuple(boxes), tuple(_for_picker(shown)),
                    usual if usual in shown else "")

    def _left_out(self, found: Found) -> str:
        """Where the rest of a list went, or nothing if all of it is there."""
        why = [f"{many} {what}" for many, what in (
            (found.unusable, "can't be used through this address"),
            (found.others, f"aren't {self.droid.title} models")) if many]
        every = len(found.models) + found.unusable + found.others
        return f" The endpoint lists {every}: {' and '.join(why)}." if why else ""


def _for_picker(models: Mapping[str, Known]) -> list[Model]:
    return [Model(name, name, efforts=one.efforts)
            for name, one in sorted(models.items())]


def _listed(given: str) -> list[str]:
    return [one.strip() for one in given.split(",") if one.strip()]


def _known_efforts(given: str) -> list[str]:
    wanted = [one.lower() for one in _listed(given)]
    if unknown := [one for one in wanted if one not in EFFORTS]:
        raise LinkError(f"There is no effort called {unknown[0]}: pick from {', '.join(EFFORTS)}.")
    return [effort for effort in EFFORTS if effort in wanted]


def _whole(given: str) -> int:
    text = given.replace(",", "").strip()
    if text and not re.fullmatch(r"[1-9][0-9]{2,8}", text):
        raise LinkError("The context size should be a whole number of tokens, such as 32768.")
    return int(text or 0)


def _count(models: Mapping[str, object]) -> str:
    return f"{len(models)} model{'' if len(models) == 1 else 's'}"


LINKS = {name: EndpointLink(droid) for name, droid in DROIDS.items()}


def nearest_effort(wanted: str, has: Sequence[str]) -> str:
    """The effort to ask for: the one that is wanted, or else the nearest the model has. "" is
    none, for a model that nobody says has any."""
    if not has or not wanted:
        return ""
    if wanted in has:
        return wanted
    below = [one for one in has if EFFORTS.index(one) < EFFORTS.index(wanted)]
    return below[-1] if below else has[0]


def real_effort(ai: str, model: str, effort: str) -> str:
    """The effort that a role's calls will really ask for, so a contract promises no other.
    The AIs that aren't connected here have what was picked."""
    if ai not in LINKS:
        return effort
    try:
        return nearest_effort(effort, LINKS[ai].reach()[1].get(model, Known()).efforts)
    except LinkError:
        return effort  # nobody can say now. The call stops, or its log says what it used


# -- what every AI offers, for these -------------------------------------------- #

def not_ready(droid: str) -> str:
    """What stops this droid from working here and what to do about it, or nothing."""
    link = LINKS[droid].show()
    if link.on:
        return ""
    return f"{DROIDS[droid].title} isn't connected. {link.says} Press the medallion to see to it."


def models(droid: str) -> list[Model]:
    """The models to pick from. It raises when nobody can say, and the panel then has none."""
    return _for_picker(LINKS[droid].reach()[1])


def unknown_models(droid: str, wanted: Sequence[str]) -> list[str]:
    """The models that aren't there. If nobody can say, nothing is wrong yet: a call with
    such a model stops."""
    try:
        have = LINKS[droid].reach()[1]
    except LinkError:
        return []
    return [f"{DROIDS[droid].title} has no model called {name}: it has {', '.join(have)}"
            for name in dict.fromkeys(wanted) if name not in have]
