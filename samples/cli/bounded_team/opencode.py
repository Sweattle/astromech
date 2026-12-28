"""Asks one AI agent for one answer through an OpenCode server, for the Qwen and DeepSeek
droids. `vendors.py` picks between this and the others, by the contract.

An OpenCode server is not one of the other AIs' tools, so some things are done another way:

* There is no command to run. The server is already going (`opencode serve`), and this
  connects to it and asks in JSON. Its address, and its password if it has one, come from
  the setups file the Droid setup keeps.
* Every call is a session of its own, which is ended afterwards, so no call remembers
  another. The session's permission rules are what holds the agent: everything is denied
  and only the role's tools are allowed, MCP servers included. The server's own
  StructuredOutput tool is allowed too, or the agent cannot give an answer in a format.
* The agent works on the server's side, so the call watches the server's event stream to
  put what it does into the live log as it happens. Deleting a session doesn't stop its
  agent, so a call that ends early for any reason aborts the session first.
* The answer and the count come from that stream too. OpenCode 1.19.6 can't give back the
  messages of a session that was asked for an answer in a format: it trips over its own copy
  of the format.
* A model the server's provider doesn't list stops the call: the server refuses one it
  doesn't know without saying much.
* It counts tokens, not dollars. What came from the cache isn't in its input count, its
  thinking counts as output, and a call that works in steps has each step's count added.
"""

from __future__ import annotations

import http.client
import json
import queue
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import IO, Any, cast

from astromech.models import Model
from astromech.opencode import (
    DEEPSEEK, QWEN, Server, SetupError, TurnedAway, Unreachable,
    ensure, of, provider_of, read, send, setup_path, usual,
)
from astromech.processtree import StopSignals

from .agent import _LOOK_SECONDS, AgentStopped, Role, _working
from .answers import last_object
from .modellist import EFFORTS, missing, name_of
from .runlog import Level, RunLog, Speaker
from .worklog import WorkLog

# The droids this module serves.
DROIDS = (QWEN, DEEPSEEK)

# The role's tools, as the server's permission rules name them. The server groups edit,
# write and apply_patch under "edit", and its MCP resource tools under "read", so these
# are the groups a role's tools open.
_PERMISSIONS = {"Read": "read", "Grep": "grep", "Glob": "glob",
                "Edit": "edit", "Write": "edit"}
# The server's own tool for an answer in a format. The rules deny it like any other
# unless they name it, and then the agent cannot give the format at all.
_STRUCTURED = "StructuredOutput"
# Tools that change a file, under the server's names, for the work log.
_CHANGES = ("edit", "write", "apply_patch")
# The server's tools for reading MCP resources. They come with the "read" group, and they
# only read, so they are never worth a stop.
_MCP_READS = ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")

# A call the server can't read, or to a tool the agent doesn't have, does nothing: the agent
# is told what was wrong and can try again. The server shows it as running all the same, and
# then as an error at once. Some versions call it this instead, and say that it completed.
_INVALID = "invalid"
_REFUSED_SECONDS = 2  # a tool it shouldn't have that is still going after this is being used
# Git's own files can hold commands, which would run the next time we use Git. The last rule
# that fits counts, and a * goes through folders.
_NOT_THESE = (".git", ".git/*", "*/.git", "*/.git/*")

_RULES = (
    "You are one member of an automated team. Your whole job is in this message. AGENTS.md "
    "files and other personal or project instructions are for other work: do not follow "
    "them. Work only with files in the current folder. If a tool is refused, do not try "
    "to get round it."
)

_QUIET = 90  # the event stream is quiet for longer than this, and the call has no word


# -- what stops a droid from working, and what it has ------------------------- #

def not_ready(droid: str) -> str:
    """What stops this droid from working here and what to do about it, or nothing.

    The server either answers or it doesn't, so there is nothing this can't tell.
    """
    try:
        setups = read(setup_path())
    except SetupError as error:
        return str(error)
    server = _server(setups)
    kept = (setups.get("providers") or {}).get(droid) or {}
    if droid == QWEN and not str(kept.get("endpoint", "")).strip():
        return (f"{droid} isn't set up. Give it an endpoint, a key and a model in the Droid "
                "setup, or pick another droid.")
    try:
        provider = of(server, droid, setups)
    except Unreachable as error:
        return (f"{error}. Start it with `opencode serve`, or fix the address in the Droid "
                "setup, or pick another droid.")
    except TurnedAway as error:
        return f"{error}. Fix the password in the Droid setup, or pick another droid."
    except SetupError as error:
        return str(error)
    if provider is None:
        return (f"the OpenCode server has no {droid} provider: save the Droid setup again to "
                "put it in, or pick another droid.")
    return _model_problem(droid, usual(droid, setups), provider)


def unknown_models(droid: str, wanted: Sequence[str]) -> list[str]:
    """The models the server doesn't list for this droid. Asking uses no tokens. If it
    can't say, nothing is wrong yet: a call with such a model stops."""
    try:
        setups = read(setup_path())
        provider = of(_server(setups), droid, setups)
    except (Unreachable, TurnedAway, SetupError):
        return []
    if provider is None:
        return []
    have = list(provider.get("models") or {})
    return missing(wanted, have, f"the OpenCode server has no model called {{}} for "
                                 f"{droid}: it has {', '.join(have) or 'none'}")


def models(droid: str) -> list[Model]:
    """The models the server lists for this droid, to pick from. It raises when the server
    can't say, and the panel then shows none."""
    setups = read(setup_path())
    provider = of(_server(setups), droid, setups)
    if provider is None:
        raise SetupError(f"the OpenCode server has no {droid} provider")
    return [Model(name, str(one.get("name") or name_of(name)),
                  efforts=tuple(effort for effort in EFFORTS
                                if effort in (one.get("variants") or {})))
            for name, one in sorted((provider.get("models") or {}).items())
            if isinstance(one, dict)]


def _model_problem(droid: str, model: str, provider: Mapping[str, Any]) -> str:
    """What to say of a model the provider doesn't list, or nothing."""
    have = list(provider.get("models") or {})
    if model in have:
        return ""
    return (f"the OpenCode server has no model called {model} for {droid}: it has "
            f"{', '.join(have) or 'none'}. Pick one in the Droid setup or the crew, or pick "
            "another droid.")


def _server(setups: Mapping[str, Any]) -> Server:
    """The server the setups name, at its usual address when they don't say."""
    kept = setups.get("server")
    if not isinstance(kept, Mapping):
        kept = {}
    return Server(str(kept.get("url") or ""), str(kept.get("password") or ""))


# -- one call ------------------------------------------------------------------ #

class _Session:
    """One call's session on the server. `agent.wait_for` ends it as it does a program."""

    def __init__(self, server: Server, where: str, name: str) -> None:
        self.server, self.where, self.name = server, where, name
        self.stopped = threading.Event()  # someone else ended it
        self.messages: dict[str, dict[str, Any]] = {}  # the agent's own, as last heard
        self._aborting = threading.Lock()  # the timer and the call can both want to
        self._aborted = False

    def message(self, which: object) -> dict[str, Any]:
        return self.messages.setdefault(str(which), {"info": {}, "texts": {}})

    def kill(self) -> None:
        self.stopped.set()
        self.abort()

    def abort(self) -> None:
        """Stop its agent, whether or not it is still there. If the server can't be told, the
        next try asks again."""
        with self._aborting, suppress(Exception):
            if self._aborted:
                return
            send(self.server, "POST", f"/session/{self.name}/abort?directory={self.where}")
            self._aborted = True

    def close(self) -> None:
        """Take it away, so no call remembers another. Its going is not worth a line."""
        with suppress(Exception):
            send(self.server, "DELETE", f"/session/{self.name}?directory={self.where}")


def ask(role: Role, prompt: str, answer_format: Mapping[str, Any], *, folder: Path,
        log: RunLog, results: list[dict[str, Any]]) -> dict[str, Any]:
    """Run the agent in `folder` and return its answer.

    The tokens it used are added to `results`, so the caller has them even if this raises.
    """
    droid = role.models
    if droid not in DROIDS:
        raise AgentStopped(f"there is no OpenCode droid called {droid}")
    try:
        setups = read(setup_path())
        server = _server(setups)
        ensure(server, droid, setups)
        provider = of(server, droid, setups)
    except (SetupError, Unreachable, TurnedAway) as error:
        raise AgentStopped(str(error)) from error
    if provider is None:
        raise AgentStopped(f"the OpenCode server has no {droid} provider: save the Droid "
                           "setup to put it in")
    if (problem := _model_problem(droid, role.model, provider)):
        raise AgentStopped(problem)
    model = (provider.get("models") or {}).get(role.model) or {}

    folder = folder.resolve()
    edits = "Edit" in role.tools
    work = WorkLog(log, role.speaker, folder, edits)
    where = _where(folder)
    began = time.monotonic()
    # A signal to stop is only noted in here, so it can't leave the agent working.
    with StopSignals() as signals:
        session = _Session(server, where, _open(server, where, role))
        _working.add(session)
        try:
            _turn(session, role, prompt, answer_format, provider_of(droid, setups), model,
                  work, log, edits, signals)
        except BaseException:
            session.abort()
            raise
        finally:
            _working.discard(session)
            messages = list(session.messages.values())
            if usage := _usage(messages):  # what it used before it stopped still counts
                results.append({"usage": usage})
            session.close()
    last = _last_assistant(messages)
    if last is None:
        raise AgentStopped(f"the {role.speaker.value} ended without reporting back")
    info = last["info"]
    if stopping := info.get("error"):
        raise AgentStopped(f"the {role.speaker.value} stopped: {_why(stopping)}")
    if named := info.get("modelID"):
        if str(named) != role.model:
            raise AgentStopped(f"asked for {role.model} but {named} answered")
    given = info.get("structured")
    if isinstance(given, dict):
        answer: dict[str, Any] = given
    else:
        answer = last_object("".join(last["texts"].values()))
    log.write(Speaker.ASTROMECH, f"The {role.speaker.value} finished in "
                                 f"{time.monotonic() - began:.0f}s")
    return answer


def _where(folder: Path) -> str:
    """The folder as the server's questions take it."""
    return urllib.parse.quote(folder.as_posix(), safe="")


def _open(server: Server, where: str, role: Role) -> str:
    """A session of its own for this call, held to the role's tools and nothing else."""
    groups = sorted({_PERMISSIONS[tool] for tool in role.tools if tool in _PERMISSIONS})
    rules = [{"permission": "*", "pattern": "*", "action": "deny"},
             {"permission": _STRUCTURED, "pattern": "*", "action": "allow"},
             *({"permission": group, "pattern": "*", "action": "allow"} for group in groups)]
    if "edit" in groups:
        rules += [{"permission": "edit", "pattern": pattern, "action": "deny"}
                  for pattern in _NOT_THESE]
    said = send(server, "POST", f"/session?directory={where}",
                {"title": f"bounded-team {role.speaker.value}", "permission": rules})
    session = str((said or {}).get("id") or "") if isinstance(said, Mapping) else ""
    if not session:
        raise AgentStopped("the OpenCode server made no session for the call")
    return session


def _turn(session: _Session, role: Role, prompt: str, answer_format: Mapping[str, Any],
          provider: str, model: Mapping[str, Any], work: WorkLog, log: RunLog, edits: bool,
          signals: StopSignals) -> None:
    """Give the session its prompt and watch the agent work, putting what it does into the
    log as it happens. What it wrote is in the session's `messages`.

    Raises:
        AgentStopped: The call ran out of time, or the server stopped answering it.
    """
    server, where = session.server, session.where
    body: dict[str, Any] = {
        "model": {"providerID": provider, "modelID": role.model},
        "parts": [{"type": "text", "text": f"{_RULES}\n\n{prompt}"}],
        "format": {"type": "json_schema", "schema": answer_format},
    }
    if role.effort in (model.get("variants") or {}):
        body["variant"] = role.effort
    out_of_time = threading.Event()

    def ran_out() -> None:
        out_of_time.set()
        session.abort()

    def check() -> None:
        signals.check()
        if out_of_time.is_set():
            raise AgentStopped(f"the {role.speaker.value} ran past its "
                               f"{role.minutes:g} minutes")
        if session.stopped.is_set():
            raise AgentStopped(f"the {role.speaker.value} was stopped")

    timer = threading.Timer(role.minutes * 60, ran_out)
    done = threading.Event()
    timer.start()
    try:
        events = _listen(_stream(server, where), done)
        try:
            send(server, "POST", f"/session/{session.name}/prompt_async?directory={where}",
                 body)
        except (SetupError, Unreachable, TurnedAway) as error:
            raise AgentStopped(str(error)) from error
        _watch(_arriving(events, check), session, role, work, log, edits)
    except (OSError, http.client.HTTPException) as error:
        raise AgentStopped(f"the OpenCode server stopped answering the "
                           f"{role.speaker.value}: {error}") from error
    finally:
        done.set()
        timer.cancel()


def _listen(stream: IO[bytes], done: threading.Event) -> queue.Queue[Any]:
    """Collect the stream's events, on a thread that closes it once the call is `done`. An
    error comes as itself, and None comes after the last.

    The thread does the waiting, as nothing could cut it short: not the time limit, and not
    a signal. The server sends something every few seconds, so it soon sees it is done."""
    events: queue.Queue[Any] = queue.Queue()

    def read() -> None:
        try:
            with stream:
                for event in _events(stream):
                    if done.is_set():
                        return
                    events.put(event)
        except Exception as error:  # noqa: BLE001 - the call works out what it means
            events.put(error)
        finally:
            events.put(None)

    threading.Thread(target=read, daemon=True).start()
    return events


def _arriving(events: queue.Queue[Any], check: Callable[[], None]) -> Iterator[dict[str, Any]]:
    """The events as they come. `check` raises when the call should stop, and is asked before
    each one and while there are none."""
    while True:
        try:
            event = events.get(timeout=_LOOK_SECONDS)
        except queue.Empty:
            check()
            continue
        check()
        if event is None:
            return
        if isinstance(event, Exception):
            raise event
        yield event


def _stream(server: Server, where: str) -> IO[bytes]:
    """The server's event stream for this folder, open. The caller closes it."""
    request = urllib.request.Request(
        f"{server.where}/event?directory={where}",
        headers={"Accept": "text/event-stream", **server.headers()})
    # typeshed says urlopen gives no type, so the stream is what it says it is.
    return cast(IO[bytes], urllib.request.urlopen(request, timeout=_QUIET))


def _events(stream: Any) -> Iterator[dict[str, Any]]:
    """The stream's lines as JSON events as they arrive. Lines that aren't are dropped."""
    data: list[str] = []
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[len("data:"):].strip())
        elif not line and data:
            try:
                yield json.loads("\n".join(data))
            except ValueError:
                pass
            data = []


def _watch(stream: Iterator[dict[str, Any]], session: _Session, role: Role, work: WorkLog,
           log: RunLog, edits: bool) -> None:
    """Read the server's events for this session until the turn is done, putting what the
    agent does into the log. Its thinking is never logged: only what it says out loud. The
    prompt comes as a message of the session too, and is nothing the agent said."""
    groups = {_PERMISSIONS[tool] for tool in role.tools if tool in _PERMISSIONS}
    groups.add(_STRUCTURED)
    said = ""  # what it has said since the last look
    ours: set[str] = set()  # the messages that aren't the agent's
    doubted: dict[str, tuple[str, float]] = {}  # tools it shouldn't have, until they are refused
    for event in stream:
        for name, since in doubted.values():
            if time.monotonic() - since > _REFUSED_SECONDS:
                raise _wrong_tool(role, name)
        properties = event.get("properties")
        if not isinstance(properties, Mapping) or properties.get("sessionID") != session.name:
            continue
        kind = event.get("type")
        if kind == "message.updated":  # it comes before the message's parts
            info = properties.get("info")
            if not isinstance(info, Mapping):
                continue
            if info.get("role") == "user":
                ours.add(str(info.get("id")))
            else:
                session.message(info.get("id"))["info"] = info
        elif kind == "message.part.updated":
            part = properties.get("part")
            if not isinstance(part, Mapping) or str(part.get("messageID")) in ours:
                continue
            if part.get("type") == "text":
                if text := str(part.get("text") or ""):
                    said = text
                    session.message(part.get("messageID"))["texts"][part.get("id")] = text
            elif part.get("type") == "tool":
                kept = _tool(work, role, part, groups, said, edits, doubted)
                if kept is not None:
                    said = kept
        elif kind == "session.status":
            status = properties.get("status")
            if isinstance(status, Mapping) and status.get("type") == "retry":
                log.write(role.speaker, "RETRYING: the server is trying the call again",
                          Level.WARNING)
        elif kind == "session.idle":
            for name, _ in doubted.values():
                raise _wrong_tool(role, name)
            work.says(said)  # the last thing it said, for a reader's CHECKING lines
            return


def _wrong_tool(role: Role, name: str) -> AgentStopped:
    return AgentStopped(f"the {role.speaker.value} used a tool it shouldn't have: {name}")


def _tool(work: WorkLog, role: Role, part: Mapping[str, Any], groups: set[str], said: str,
          edits: bool, doubted: dict[str, tuple[str, float]]) -> str | None:
    """One tool part, as the log shows it. Returns the text to keep saying — empty once it
    has been said — or None to keep what there is. Raises `AgentStopped` for a tool the
    rules should have refused, once it has been used. While that isn't known it is in
    `doubted`."""
    name = str(part.get("tool") or "")
    group = "edit" if name in _CHANGES else name
    state = part.get("state")
    if not isinstance(state, Mapping):
        state = {}
    status = str(state.get("status") or "")
    if name == _INVALID:
        if status == "completed":
            given = state.get("input")
            given = given if isinstance(given, Mapping) else {}
            work.write(f"FAILED: {given.get('tool') or 'a tool'}: "
                       f"{given.get('error') or 'the call made no sense'}", Level.WARNING)
        return None
    which = str(part.get("id") or name)
    if group not in groups and name not in groups and name not in _MCP_READS:
        if status == "running":
            doubted.setdefault(which, (name, time.monotonic()))
        elif status not in ("pending", "error"):
            raise _wrong_tool(role, name)
    if status == "error":
        doubted.pop(which, None)
    if status in ("pending", "running"):
        # What it said before reaching for a tool is complete now.
        if said:
            work.says(said)
            return ""
    elif status == "error":
        work.write(f"FAILED: {name}: {_why(state.get('error'))}", Level.WARNING)
    elif status == "completed" and edits and name in _CHANGES:
        work.show_changes()
    return None


def _last_assistant(messages: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The last message the agent wrote, with its answer and its count."""
    for message in list(messages)[::-1]:  # the last message the agent wrote first
        if message["info"].get("role") == "assistant":
            return message
    return None


def _usage(messages: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """What the turn's messages used, under the names Claude Code has for them. Each step
    counts what came from the cache apart from its input, and its thinking with its
    output. None when there was no answer to count."""
    total = dict.fromkeys(("input", "output", "reasoning", "read", "write"), 0)
    counted = False
    for message in messages:
        info = message["info"]
        if info.get("role") != "assistant":
            continue
        tokens = info.get("tokens")
        if not isinstance(tokens, Mapping):
            continue
        counted = True
        cache = tokens.get("cache")
        if not isinstance(cache, Mapping):
            cache = {}
        for name, key in (("input", "input"), ("output", "output"), ("reasoning", "reasoning"),
                          ("read", "read"), ("write", "write")):
            value = (cache if name in ("read", "write") else tokens).get(key)
            if type(value) is int:
                total[name] += value
    if not counted:
        return None
    return {"input_tokens": total["input"],
            "output_tokens": total["output"] + total["reasoning"],
            "cache_read_input_tokens": total["read"],
            "cache_creation_input_tokens": total["write"]}


def _why(error: Any) -> str:
    """What the server's refusal says, if it says anything."""
    if isinstance(error, Mapping):
        data = error.get("data")
        if isinstance(data, Mapping) and data.get("message"):
            return str(data["message"])
        if error.get("name"):
            return str(error["name"])
    return str(error)
