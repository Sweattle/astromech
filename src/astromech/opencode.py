"""The OpenCode server: where the Qwen and DeepSeek droids run, and what their setups say.

Neither of those two droids has a tool that fits the way the bounded team asks an agent, so
they run through an OpenCode server that is already going (``opencode serve``): astromech
connects to it and asks in JSON. This is the part they and the panel share: where the
setups are kept, how to talk to the server, and how a droid's provider is put into it. The
runbook's ``samples.cli.bounded_team.opencode`` asks the agents through it, and the panel's
Droid setup edits the setups.

A setup is a file kept like the droids' crews, and whoever needs it is told where it is by
``ASTROMECH_DROID_PROVIDERS`` in its environment. The panel sets that for the runs it
starts and for its own checks:

    {"server": {"url": "http://127.0.0.1:4096", "password": ""},
     "providers": {"Qwen": {"endpoint": "http://127.0.0.1:9092/v1",
                            "key": "...", "model": "qwen4-35b-a3b-nvfp4-basalt"},
                   "DeepSeek": {"endpoint": "", "key": "",
                                "model": "deepseek-v4.1-flash-free"}}}

An empty endpoint means the droid uses the OpenCode server's own free tier, which needs no
endpoint or key. Only what changes in an OpenAI-compatible provider is kept: the endpoint,
the key and the model. The rest of it is static, so it is never asked for.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .groups import replace_file

# The environment a run is told where the setups file is by. The panel sets it, so the
# runs it starts and the checks it makes all read the same file.
SETUP_ENV = "ASTROMECH_DROID_PROVIDERS"

QWEN = "Qwen"
DEEPSEEK = "DeepSeek"

# What `opencode serve` listens on when nothing says otherwise.
DEFAULT_SERVER = "http://127.0.0.1:4096"

# What each droid uses before its setup says otherwise. DeepSeek's is the OpenCode server's
# own free tier, which needs no endpoint or key.
_USUAL = {QWEN: "qwen4-35b-a3b-nvfp4-basalt", DEEPSEEK: "deepseek-v4.1-flash-free"}
# The droid whose empty endpoint means the server's own provider, and that provider's name.
_BUILTIN = {DEEPSEEK: "opencode"}

# What a provider astromech puts in the server's config is called, so it is kept apart from
# this person's own.
_PREFIX = "astromech-"

_QUICK = 10  # seconds for a question that is only looked at

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/\[\]-]*")
_URL = re.compile(r"https?://\S+")


class SetupError(Exception):
    """The setups file, or what was given for one, can't be used."""


class Unreachable(Exception):
    """The server didn't answer at all: it isn't going, or the address is wrong."""


class TurnedAway(Exception):
    """The server answered, but not to us: the password is wrong."""


@dataclass(frozen=True)
class Server:
    """The OpenCode server a run or the panel talks to. It may want a password."""

    url: str
    password: str = ""

    def headers(self) -> dict[str, str]:
        """What a server with a password wants on every request. It is asked in Basic, as
        its own 401 says, under the name its clients use."""
        if not self.password:
            return {}
        pair = base64.b64encode(f"opencode:{self.password}".encode()).decode()
        return {"Authorization": f"Basic {pair}"}

    @property
    def where(self) -> str:
        return self.url.rstrip("/") or DEFAULT_SERVER


def send(server: Server, method: str, path: str, body: Any = None,
         timeout: float = _QUICK) -> Any:
    """One JSON question to the server, and its JSON answer. Raises `Unreachable` when it
    doesn't answer, `TurnedAway` when the password is wrong, and `SetupError` with what the
    server said of any other refusal."""
    request = urllib.request.Request(
        server.where + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Accept": "application/json", **server.headers()},
    )
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            said = answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise TurnedAway(
                f"the OpenCode server at {server.where} turned the password away") from error
        raise SetupError(f"the OpenCode server at {server.where} refused the {path} "
                         f"question: {_why(error)}") from error
    except (urllib.error.URLError, OSError, TimeoutError) as error:
        raise Unreachable(
            f"the OpenCode server at {server.where} isn't answering: {error}") from error
    try:
        return json.loads(said) if said.strip() else None
    except ValueError:
        raise SetupError(
            f"the OpenCode server at {server.where} answered something that isn't JSON "
            f"for {path}") from None


def _why(error: urllib.error.HTTPError) -> str:
    """What the server's refusal says, if it says anything."""
    try:
        said = json.loads(error.read().decode("utf-8", "replace"))
        data = said.get("data") if isinstance(said, dict) else None
        message = data.get("message") if isinstance(data, dict) else None
        return str(message or said)[:200]
    except (OSError, ValueError, AttributeError):
        return f"HTTP {error.code}"


# -- the setups file ---------------------------------------------------------- #

def setup_path() -> Path | None:
    """Where the setups are kept, if anyone says."""
    given = os.environ.get(SETUP_ENV, "").strip()
    return Path(given) if given else None


def usual(droid: str, setups: Mapping[str, Any] | None = None) -> str:
    """The model this droid uses: what its setup says, or the one it starts with."""
    kept = ((setups or {}).get("providers") or {}).get(droid) or {}
    return str(kept.get("model") or _USUAL.get(droid, "")).strip()


def provider_of(droid: str, setups: Mapping[str, Any]) -> str:
    """The provider this droid's calls name in the OpenCode server's config."""
    kept = (setups.get("providers") or {}).get(droid) or {}
    if not str(kept.get("endpoint", "")).strip() and droid in _BUILTIN:
        return _BUILTIN[droid]
    return f"{_PREFIX}{droid.lower()}"


def _empty() -> dict[str, Any]:
    return {"server": {"url": DEFAULT_SERVER, "password": ""},
            "providers": {droid: {"endpoint": "", "key": "", "model": _USUAL[droid]}
                          for droid in (QWEN, DEEPSEEK)}}


def read(path: Path | None) -> dict[str, Any]:
    """The setups, with what isn't kept in them filled in. Raises `SetupError` for a file
    that can't be read or doesn't make sense. There is no file until the Droid setup has
    been saved once."""
    kept = _empty()
    if path is None:
        return kept
    try:
        said = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return kept
    except (OSError, ValueError) as error:
        raise SetupError(f"the setups file {path} can't be read: {error}") from error
    if not isinstance(said, dict):
        raise SetupError(f"the setups file {path} doesn't make sense")
    _into(kept, said, "")
    return kept


def checked(given: Mapping[str, Any], current: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What the Droid setup's press gave, over what is kept: a blank key or password keeps
    the one already there. Raises `SetupError` for anything that doesn't make sense."""
    kept = dict(current) if current is not None else _empty()
    kept["server"] = dict(kept.get("server") or {})
    kept["providers"] = {droid: dict(one) for droid, one in (kept.get("providers") or {}).items()}
    for name in ("url", "password"):
        if name in given.get("server", {}):
            value = str(given["server"][name] or "").strip()
            if name == "password" and not value:
                continue  # a blank one keeps what is there
            if name == "url" and value and not _URL.fullmatch(value):
                raise SetupError(f"the OpenCode server's address isn't one: {value!r}")
            kept["server"][name] = value or DEFAULT_SERVER
    for droid in (QWEN, DEEPSEEK):
        one = (given.get("providers") or {}).get(droid) or {}
        mine = kept["providers"].setdefault(droid, {"endpoint": "", "key": "", "model": ""})
        for name in ("endpoint", "key", "model"):
            if name not in one:
                continue
            value = str(one[name] or "").strip()
            if name == "endpoint" and value and not _URL.fullmatch(value):
                raise SetupError(f"{droid}'s endpoint isn't one: {value!r}")
            if name == "model" and value and not _MODEL.fullmatch(value):
                raise SetupError(f"{droid}'s model isn't the name of a model: {value!r}")
            if not value and name == "key":
                continue  # a blank one keeps what is there
            mine[name] = value
        if not mine.get("model"):
            mine["model"] = _USUAL[droid]
    return kept


def write(path: Path, setups: Mapping[str, Any]) -> None:
    """Keep the setups, replacing the file. It is kept even when the server can't be told,
    so the Droid setup says what happened rather than losing the press. It holds keys, so
    only its owner can read it."""
    replace_file(path, json.dumps(setups, indent=2) + "\n", private=True)


def _into(kept: dict[str, Any], said: Mapping[str, Any], where: str) -> None:
    """One part of a setups file over what is kept, saying what is wrong with it."""
    for name, value in said.items():
        at = f"{where}{name}"
        if name == "server":
            if not isinstance(value, dict):
                raise SetupError(f"the server in {at} isn't a set of things")
            for part in ("url", "password"):
                if part in value:
                    if not isinstance(value[part], str):
                        raise SetupError(f"{at}.{part} isn't text")
                    kept["server"][part] = value[part]
            if not _URL.fullmatch(kept["server"]["url"] or ""):
                raise SetupError(f"the OpenCode server's address isn't one: "
                                 f"{kept['server']['url']!r}")
        elif name == "providers":
            if not isinstance(value, dict):
                raise SetupError(f"the providers in {at} aren't a set of things")
            for droid, one in value.items():
                if droid not in (QWEN, DEEPSEEK):
                    continue  # another runbook's droid isn't ours to say
                if not isinstance(one, dict):
                    raise SetupError(f"{at}.{droid} isn't a set of things")
                mine = kept["providers"].setdefault(
                    droid, {"endpoint": "", "key": "", "model": ""})
                for part in ("endpoint", "key", "model"):
                    if part in one:
                        if not isinstance(one[part], str):
                            raise SetupError(f"{at}.{droid}.{part} isn't text")
                        mine[part] = one[part]
                if mine["endpoint"] and not _URL.fullmatch(mine["endpoint"]):
                    raise SetupError(f"{droid}'s endpoint isn't one: {mine['endpoint']!r}")
                if mine["model"] and not _MODEL.fullmatch(mine["model"]):
                    raise SetupError(f"{droid}'s model isn't the name of a model: "
                                     f"{mine['model']!r}")
        else:
            raise SetupError(f"{at} isn't part of a setup")


# -- putting a droid's provider into the server ------------------------------- #

def block(droid: str, setups: Mapping[str, Any]) -> dict[str, Any]:
    """The provider's block for the server's config: an OpenAI-compatible one, with only
    what changes in it."""
    kept = (setups.get("providers") or {}).get(droid) or {}
    model = usual(droid, setups)
    return {
        "name": f"Astromech {droid}",
        "npm": "@ai-sdk/openai-compatible",
        "options": {"baseURL": str(kept.get("endpoint", "")).strip(),
                    "apiKey": str(kept.get("key", "")).strip()},
        "models": {model: {"name": model}},
    }


def ensure(server: Server, droid: str, setups: Mapping[str, Any]) -> None:
    """Make sure the server's config has this droid's provider, as its setup says. What is
    already there and the same is left alone; what differs is put in, so a changed endpoint,
    key or model reaches the server. The server's own free tier has nothing to put."""
    kept = (setups.get("providers") or {}).get(droid) or {}
    if not str(kept.get("endpoint", "")).strip():
        # The server's own free tier: there is nothing to put.
        return
    provider = provider_of(droid, setups)
    wanted = block(droid, setups)
    said = send(server, "GET", "/config/providers")
    found = next((one for one in (said or {}).get("providers", [])
                  if isinstance(one, dict) and one.get("id") == provider), None)
    if found and _same(found, wanted):
        return
    send(server, "PATCH", "/global/config", {"provider": {provider: wanted}})


def _same(found: Mapping[str, Any], wanted: Mapping[str, Any]) -> bool:
    """Whether the server's provider is what the setup asks for: its endpoint, its key and
    its model. The server may know the model by more than the name, so only what is put in
    is compared."""
    options, models = found.get("options"), found.get("models")
    if not isinstance(options, Mapping) or not isinstance(models, Mapping):
        return False
    return (str(options.get("baseURL", "")).strip()
            == str(wanted["options"]["baseURL"]).strip()
            and str(options.get("apiKey", "")) == str(wanted["options"]["apiKey"])
            and all(name in models for name in wanted["models"]))


def of(server: Server, droid: str, setups: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the server says of this droid's provider: its models and what they have, or
    None when the server has no such provider. Asking uses no tokens. What stops the
    asking is raised, so each caller can say what it means."""
    said = send(server, "GET", "/config/providers")
    provider = provider_of(droid, setups)
    return next((one for one in (said or {}).get("providers", [])
                 if isinstance(one, dict) and one.get("id") == provider), None)
