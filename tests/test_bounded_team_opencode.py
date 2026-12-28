"""The team with Qwen and DeepSeek doing the work, through a pretend OpenCode server.

The server is faked at `urllib.request.urlopen`, the one seam both the setups client and
the vendor's event stream go through, so no test calls a real server or a real AI. What
the vendor does with the server's answers is the subject: the rules that hold the agent,
the words it says when something stops it, and the count of what it used.
"""

from __future__ import annotations

import base64
import email.message
import io
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from astromech.opencode import (
    DEEPSEEK, QWEN, SetupError, block, checked, ensure, provider_of, read, write,
)
from astromech.processtree import StopSignals
from samples.cli.bounded_team import opencode
from samples.cli.bounded_team.agent import AgentStopped, Role, wait_for
from samples.cli.bounded_team.contract import _NOTES
from samples.cli.bounded_team.roles import CREWS, crew
from samples.cli.bounded_team.runlog import RunLog, Speaker
from samples.cli.bounded_team.vendors import VENDORS, ask

_BASEALT = "qwen4-35b-a3b-nvfp4-basalt"
_FREE = "deepseek-v4.1-flash-free"
_ENDPOINT = "http://127.0.0.1:9092/v1"
_KEY = "sk-pretend"
_FORMAT = {"type": "object", "properties": {"answer": {"type": "string"}},
           "required": ["answer"]}


class _Answer:
    """What the pretend server hands back: JSON for a question to read, or the lines of
    an event stream to walk. Both are closed with a `with`."""

    def __init__(self, payload: Any = None, lines: list[bytes] | None = None) -> None:
        self._payload = b"" if payload is None else json.dumps(payload).encode()
        self._lines = lines or []

    def read(self) -> bytes:
        return self._payload

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._lines)

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *args: Any) -> None:
        pass


class PretendServer:
    """A fake OpenCode server behind `urllib.request.urlopen`. It keeps the sessions the
    vendor makes, answers what the setups file asks of it, and records every question, so
    a test can say what was asked and what came of it."""

    def __init__(self) -> None:
        self.providers: list[dict[str, Any]] = []
        self.sessions: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, Any]] = []  # (method, path, body)
        self.events: list[dict[str, Any]] = []  # what the event stream carries
        self.messages: list[dict[str, Any]] = []  # what the agent wrote, told before it is idle
        self.aborted: list[str] = []
        self.ended: list[str] = []  # each abort and delete, with its folder
        self.deleted: list[str] = []
        self.patched: list[dict[str, Any]] = []
        self.down = False  # the server isn't going at all
        self.password = ""  # the password it wants; "" means it wants none
        self._next = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(urllib.request, "urlopen", self)

    def __call__(self, request: urllib.request.Request,
                 timeout: float | None = None) -> _Answer:
        method = request.get_method()
        url = urllib.parse.urlsplit(request.full_url)
        if self.down:
            raise urllib.error.URLError("connection refused")
        if self.password and not _asked_with(request, self.password):
            raise _refused(request.full_url)
        given = request.data
        body = json.loads(given.decode()) if isinstance(given, bytes) else None
        self.calls.append((method, url.path, body))
        if (method, url.path) == ("GET", "/config/providers"):
            return _Answer({"providers": self.providers})
        if (method, url.path) == ("PATCH", "/global/config"):
            assert body is not None
            self.patched.append(body)
            return _Answer({})
        if method == "POST" and url.path == "/session":
            return _Answer(self._opened(body))
        if method == "GET" and url.path == "/event":
            lines: list[bytes] = []
            for event in self._told():
                lines += [b"data: " + json.dumps(event).encode(), b""]
            return _Answer(lines=lines)
        session = _session_of(url.path)
        if session is not None:
            if url.path.endswith("/prompt_async"):
                assert session in self.sessions
                self.sessions[session]["prompt"] = body
                return _Answer({})
            if url.path.endswith("/message"):  # as 1.19.6 does after a call with a format
                raise urllib.error.HTTPError(request.full_url, 400, "Bad Request",
                                             email.message.Message(), io.BytesIO(b"{}"))
            if url.path.endswith("/abort") or method == "DELETE":
                self.ended.append(f"{method} {url.query}")
            if url.path.endswith("/abort"):
                self.aborted.append(session)
                return _Answer({})
            if method == "DELETE":
                self.deleted.append(session)
                self.sessions.pop(session, None)
                return _Answer({})
        raise AssertionError(f"the pretend server has no {method} {url.path}")

    def _told(self) -> Iterator[dict[str, Any]]:
        """The events, with the messages the agent wrote just before the turn ends."""
        for event in self.events:
            if event["type"] == "session.idle":
                session = event["properties"]["sessionID"]
                for number, one in enumerate(self.messages):
                    which = f"msg_told_{number}"
                    yield {"type": "message.updated", "properties": {
                        "sessionID": session, "info": {**one["info"], "id": which}}}
                    for part in one["parts"]:
                        yield _part(session, {**part, "messageID": which})
            yield event

    def _opened(self, body: Any) -> dict[str, Any]:
        self._next += 1
        session = f"ses_{self._next}"
        self.sessions[session] = {"created": body}
        return {"id": session}

    def asked(self, tail: str) -> list[tuple[str, str, Any]]:
        """The questions whose path ends with `tail`."""
        return [one for one in self.calls if one[1].endswith(tail)]


def _asked_with(request: urllib.request.Request, password: str) -> bool:
    """Whether the request carries the password the server wants, in Basic, under the
    name its clients use."""
    want = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
    for name, value in request.headers.items():
        if name.lower() == "authorization":
            return value == want
    return False


def _refused(url: str) -> urllib.error.HTTPError:
    """The server's 401, as `send` reads it."""
    said = json.dumps({"name": "Unauthorized",
                       "data": {"message": "Not authenticated"}}).encode()
    return urllib.error.HTTPError(url, 401, "Unauthorized", email.message.Message(),
                                  io.BytesIO(said))


def _session_of(path: str) -> str | None:
    """The session id in a /session/... path, if there is one."""
    parts = path.strip("/").split("/")
    return parts[1] if len(parts) > 1 and parts[0] == "session" else None


# -- what the tests hand the vendor ------------------------------------------------ #

@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> PretendServer:
    made = PretendServer()
    made.install(monkeypatch)
    return made


@pytest.fixture
def setups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The setups file, where nobody has said otherwise yet."""
    path = tmp_path / "droid-providers.json"
    monkeypatch.setenv("ASTROMECH_DROID_PROVIDERS", str(path))
    return path


def _keep_qwen(path: Path, model: str = _BASEALT) -> None:
    """A Qwen setup with an endpoint, a key and a model."""
    path.write_text(json.dumps({"providers": {"Qwen": {
        "endpoint": _ENDPOINT, "key": _KEY, "model": model}}}), encoding="utf-8")


def _qwen_provider(model: str = _BASEALT,
                   variants: dict[str, Any] | None = None) -> dict[str, Any]:
    """What the server says of Qwen's provider once the setup has been put into it."""
    return {"id": "astromech-qwen", "name": "Astromech Qwen",
            "options": {"baseURL": _ENDPOINT, "apiKey": _KEY},
            "models": {model: {"name": model, "variants": variants or {}}}}


def _deepseek_provider() -> dict[str, Any]:
    """What the server says of its own free tier."""
    return {"id": "opencode", "models": {_FREE: {"name": _FREE}}}


def _role(models: str = QWEN, model: str = _BASEALT,
          tools: tuple[str, ...] = ("Read", "Grep", "Glob"),
          effort: str = "high") -> Role:
    return Role(Speaker.PLANNER, model, effort, tools, 15, 0, models)


def _part(session: str, part: dict[str, Any]) -> dict[str, Any]:
    """One part of a message, as the event stream carries it."""
    return {"type": "message.part.updated",
            "properties": {"sessionID": session,
                           "part": {"id": "prt_1", "messageID": "msg_1", **part}}}


def _idle(session: str) -> dict[str, Any]:
    return {"type": "session.idle", "properties": {"sessionID": session}}


def _message(answer: Any = None, *, model: str = _BASEALT,
             tokens: dict[str, Any] | None = None, said: str = "",
             **more: Any) -> dict[str, Any]:
    """One message the agent wrote."""
    info: dict[str, Any] = {"role": "assistant", "modelID": model, "finish": "end", **more}
    if answer is not None:
        info["structured"] = answer
    if tokens is not None:
        info["tokens"] = tokens
    return {"info": info,
            "parts": [{"type": "text", "text": said}] if said else []}


# -- one call, end to end ---------------------------------------------------------- #

def test_a_call_goes_through_the_server_and_comes_back(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider(variants={"low": {}, "high": {}, "xhigh": {}})]
    server.events = [
        _part("ses_1", {"type": "text", "text": "CHECKING: the sum adds up"}),
        _part("ses_1", {"type": "tool", "tool": "read",
                        "state": {"status": "completed"}}),
        _idle("ses_1"),
    ]
    server.messages = [_message({"answer": "Paris"},
                                tokens={"input": 100, "output": 50, "reasoning": 20,
                                        "cache": {"read": 500, "write": 30}})]
    work = tmp_path / "work"
    work.mkdir()
    results: list[dict[str, Any]] = []

    answer = opencode.ask(_role(), "What is the capital of France?", _FORMAT,
                          folder=work, log=RunLog(tmp_path / "run.log"), results=results)

    assert answer == {"answer": "Paris"}
    [created] = server.asked("/session")
    assert created[2]["title"] == "bounded-team Planner"  # the server skips its own titling
    [(method, path, body)] = server.asked("/prompt_async")
    assert method == "POST" and path == "/session/ses_1/prompt_async"
    assert body["model"] == {"providerID": "astromech-qwen", "modelID": _BASEALT}
    assert body["variant"] == "high"  # the model declares it, so it is sent
    assert body["format"] == {"type": "json_schema", "schema": _FORMAT}
    [text] = body["parts"]
    assert text["type"] == "text"
    assert opencode._RULES in text["text"]
    assert "What is the capital of France?" in text["text"]
    assert server.deleted == ["ses_1"]  # no call remembers another
    assert results == [{"usage": {"input_tokens": 100, "output_tokens": 70,
                                  "cache_read_input_tokens": 500,
                                  "cache_creation_input_tokens": 30}}]
    said = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "CHECKING: the sum adds up" in said
    assert "finished in" in said


def test_the_rules_hold_the_agent_to_the_roles_tools(server: PretendServer) -> None:
    coder = _role(tools=("Read", "Grep", "Glob", "Edit", "Write"))
    session = opencode._open(opencode._server({}), "C%3A%2Fwork", coder)
    assert session == "ses_1"
    [(_, _, body)] = server.asked("/session")
    rules = body["permission"]
    assert rules[0] == {"permission": "*", "pattern": "*", "action": "deny"}
    # The server's own tool for an answer in a format, or the agent cannot give one.
    assert {"permission": "StructuredOutput", "pattern": "*", "action": "allow"} in rules
    # Edit and Write are one group under the server's names, and each rule appears once.
    allowed = sorted(rule["permission"] for rule in rules[2:] if rule["action"] == "allow")
    assert allowed == ["edit", "glob", "grep", "read"]
    # The last rule that fits counts, so these come after what they take away from.
    assert rules[-4:] == [{"permission": "edit", "pattern": pattern, "action": "deny"}
                          for pattern in (".git", ".git/*", "*/.git", "*/.git/*")]


def test_a_model_the_provider_does_not_list_stops_the_call(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="no model called qwen-7b"):
        opencode.ask(_role(model="qwen-7b"), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])
    assert server.sessions == {}  # the call never reached the agent


def test_a_droid_with_no_provider_stops(server: PretendServer, setups: Path,
                                        tmp_path: Path) -> None:
    _keep_qwen(setups)
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="has no Qwen provider"):
        opencode.ask(_role(), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])
    assert opencode.not_ready(QWEN) == (
        "the OpenCode server has no Qwen provider: save the Droid setup again to put it "
        "in, or pick another droid.")


def test_a_server_that_is_not_going_says_so(server: PretendServer, setups: Path,
                                            tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.down = True
    said = opencode.not_ready(QWEN)
    assert "isn't answering" in said and "opencode serve" in said
    # DeepSeek's free tier still needs the server to answer.
    assert "isn't answering" in opencode.not_ready(DEEPSEEK)
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="isn't answering"):
        opencode.ask(_role(), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])


def test_a_wrong_password_is_turned_away(server: PretendServer, setups: Path) -> None:
    _keep_qwen(setups)
    server.password = "hunter2"
    server.providers = [_qwen_provider()]
    assert "Fix the password" in opencode.not_ready(QWEN)
    setups.write_text(json.dumps({
        "server": {"password": "hunter2"},
        "providers": {"Qwen": {"endpoint": _ENDPOINT, "key": _KEY, "model": _BASEALT}}}),
        encoding="utf-8")
    assert opencode.not_ready(QWEN) == ""  # with the right one, the server answers


def test_deepseek_uses_the_servers_own_free_tier(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    server.providers = [_deepseek_provider()]
    assert provider_of(DEEPSEEK, read(setups)) == "opencode"  # no setups file yet
    work = tmp_path / "work"
    work.mkdir()
    server.events = [_idle("ses_1")]
    server.messages = [_message({"answer": "42"}, model=_FREE)]
    answer = opencode.ask(_role(models=DEEPSEEK, model=_FREE), "What is 6*7?", _FORMAT,
                          folder=work, log=RunLog(tmp_path / "run.log"), results=[])
    assert answer == {"answer": "42"}
    assert server.patched == []  # the free tier has nothing to put in
    [(method, path, body)] = server.asked("/prompt_async")
    assert method == "POST"
    assert body["model"] == {"providerID": "opencode", "modelID": _FREE}
    assert "variant" not in body  # the free model declares no variants


def test_a_changed_setup_reaches_the_server(server: PretendServer, setups: Path) -> None:
    _keep_qwen(setups)
    server.providers = [{"id": "astromech-qwen",
                         "options": {"baseURL": "http://old.example/v1", "apiKey": "old"},
                         "models": {_BASEALT: {"name": _BASEALT}}}]
    ensure(opencode._server({}), QWEN, read(setups))
    [body] = server.patched
    assert body == {"provider": {"astromech-qwen": block(QWEN, read(setups))}}
    assert block(QWEN, read(setups))["options"] == {"baseURL": _ENDPOINT, "apiKey": _KEY}
    # What is already the same is left alone.
    server.patched.clear()
    server.providers = [{"id": "astromech-qwen",
                         "options": {"baseURL": _ENDPOINT, "apiKey": _KEY},
                         "models": {_BASEALT: {"name": _BASEALT}}}]
    ensure(opencode._server({}), QWEN, read(setups))
    assert server.patched == []


def test_the_count_of_a_call_that_worked_in_steps_is_added(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [_idle("ses_1")]
    server.messages = [
        _message(tokens={"input": 100, "output": 50, "reasoning": 20,
                         "cache": {"read": 500, "write": 30}}),
        _message({"answer": "done"},
                 tokens={"input": 200, "output": 80, "reasoning": 10,
                         "cache": {"read": 600, "write": 0}}),
    ]
    work = tmp_path / "work"
    work.mkdir()
    results: list[dict[str, Any]] = []
    opencode.ask(_role(), "hi", _FORMAT, folder=work,
                 log=RunLog(tmp_path / "run.log"), results=results)
    # Each step counts what came from the cache apart from its input, and its thinking
    # with its output; the turn is the sum of its steps.
    assert results == [{"usage": {"input_tokens": 300, "output_tokens": 160,
                                  "cache_read_input_tokens": 1100,
                                  "cache_creation_input_tokens": 30}}]


def test_a_call_that_ran_past_its_minutes_is_ended(
        server: PretendServer, setups: Path, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [_idle("ses_1")]
    made: list[_FakeTimer] = []

    class _FakeTimer:
        """A timer that goes off at once, so the test doesn't wait for minutes."""

        def __init__(self, when: float, then: Any) -> None:
            made.append(self)
            self.when, self.then, self.cancelled = when, then, False
            then()

        def start(self) -> None:
            pass

        def cancel(self) -> None:
            self.cancelled = True

    monkeypatch.setattr(threading, "Timer", _FakeTimer)
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="ran past its 15 minutes"):
        opencode.ask(_role(), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])
    [timer] = made
    assert timer.when == 15 * 60  # the role's minutes
    assert server.aborted == ["ses_1"]
    assert server.deleted == ["ses_1"]  # the session ends even when the call stops
    folder = f"directory={urllib.parse.quote(work.resolve().as_posix(), safe='')}"
    assert server.ended == [f"POST {folder}", f"DELETE {folder}"]


def test_a_tool_the_rules_should_have_refused_stops_the_call(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [
        _part("ses_1", {"type": "tool", "tool": "bash", "state": {"status": "running"}}),
        _idle("ses_1"),
    ]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="used a tool it shouldn't have: bash"):
        opencode.ask(_role(), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])
    assert server.aborted == ["ses_1"]  # deleting it wouldn't stop the agent


# What OpenCode 1.19.6 sends for a tool the agent doesn't have, and what others may.
@pytest.mark.parametrize("after", [
    [("bash", {"status": "running"}), ("bash", {"status": "error", "error": "no such tool"})],
    [("invalid", {"status": "running"}),
     ("invalid", {"status": "completed", "input": {"tool": "bash", "error": "no such tool"}})]])
def test_a_call_the_server_could_not_read_is_left_to_the_agent(
        server: PretendServer, setups: Path, tmp_path: Path,
        after: list[tuple[str, dict[str, Any]]]) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [
        _part("ses_1", {"type": "tool", "tool": "bash", "state": {"status": "pending"}}),
        *(_part("ses_1", {"type": "tool", "tool": name, "state": state})
          for name, state in after),
        _idle("ses_1"),
    ]
    server.messages = [_message({"answer": "ok"})]
    work = tmp_path / "work"
    work.mkdir()
    assert opencode.ask(_role(), "hi", _FORMAT, folder=work,
                        log=RunLog(tmp_path / "run.log"), results=[]) == {"answer": "ok"}
    said = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert said.count("FAILED: bash: no such tool") == 1
    assert server.aborted == []


def test_the_prompt_is_not_logged_as_the_agents_words(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [
        {"type": "message.updated", "properties": {
            "sessionID": "ses_1", "info": {"id": "msg_0", "role": "user"}}},
        _part("ses_1", {"type": "text", "text": "CHECKING: our words", "messageID": "msg_0"}),
        _part("ses_1", {"type": "tool", "tool": "read", "state": {"status": "running"}}),
        _part("ses_1", {"type": "text", "text": "CHECKING: its words"}),
        _idle("ses_1"),
    ]
    server.messages = [_message({"answer": "ok"})]
    work = tmp_path / "work"
    work.mkdir()
    opencode.ask(_role(), "hi", _FORMAT, folder=work,
                 log=RunLog(tmp_path / "run.log"), results=[])
    said = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "its words" in said and "our words" not in said


@pytest.mark.parametrize("then", [
    _part("ses_1", {"type": "tool", "tool": "bash", "state": {"status": "completed"}}),
    {"type": "server.heartbeat", "properties": {}}])
def test_a_wrong_tool_that_is_used_stops_the_call_before_the_turn_ends(
        server: PretendServer, setups: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        then: dict[str, Any]) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    monkeypatch.setattr(opencode, "_REFUSED_SECONDS", -1)  # any time is too long
    server.events = [
        _part("ses_1", {"type": "tool", "tool": "bash", "state": {"status": "running"}}), then]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="used a tool it shouldn't have: bash"):
        opencode.ask(_role(), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])


class _Endless(_Answer):
    """An event stream that goes on until the test ends it."""

    def __init__(self) -> None:
        super().__init__()
        self.reading, self.over = threading.Event(), threading.Event()

    def __iter__(self) -> Iterator[bytes]:
        self.reading.set()
        self.over.wait(30)
        return iter(())


def test_being_told_to_stop_ends_the_agents_on_other_threads(
        server: PretendServer, setups: Path, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    stream = _Endless()
    monkeypatch.setattr(opencode, "_stream", lambda server, where: stream)
    work = tmp_path / "work"
    work.mkdir()

    class _Told:
        """Someone presses Ctrl+C once the agent is at work."""

        def check(self) -> None:
            if stream.reading.is_set():
                raise KeyboardInterrupt

    try:
        with ThreadPoolExecutor() as pool:
            call = pool.submit(opencode.ask, _role(), "hi", _FORMAT, folder=work,
                               log=RunLog(tmp_path / "run.log"), results=[])
            with pytest.raises(KeyboardInterrupt):
                wait_for([call], cast(StopSignals, _Told()))
            with pytest.raises(AgentStopped, match="was stopped"):
                call.result()
    finally:
        stream.over.set()
    assert server.aborted == server.deleted == ["ses_1"]


def test_a_signal_on_the_main_thread_ends_the_agent(
        server: PretendServer, setups: Path, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    stream = _Endless()
    monkeypatch.setattr(opencode, "_stream", lambda server, where: stream)

    def told(signals: StopSignals) -> None:
        raise SystemExit(143)

    monkeypatch.setattr(StopSignals, "check", told)
    work = tmp_path / "work"
    work.mkdir()
    try:
        with pytest.raises(SystemExit):
            opencode.ask(_role(), "hi", _FORMAT, folder=work,
                         log=RunLog(tmp_path / "run.log"), results=[])
    finally:
        stream.over.set()
    assert server.aborted == server.deleted == ["ses_1"]


def test_the_team_uses_the_model_in_the_droid_setup(setups: Path) -> None:
    assert crew(QWEN) == CREWS[QWEN]  # nothing has been set
    _keep_qwen(setups, model="qwen-1")
    team = crew(QWEN, "coder=qwen-2:low")
    assert {role.model for role in (team.planner, *team.team[1:], team.lens_reviewer)} == {
        "qwen-1"}
    assert (team.coder.model, team.coder.effort) == ("qwen-2", "low")
    assert crew(DEEPSEEK) == CREWS[DEEPSEEK]
    setups.write_text("not JSON", encoding="utf-8")
    assert crew(QWEN) == CREWS[QWEN]  # the droid's own check says what is wrong


def test_the_owner_is_told_where_the_code_goes() -> None:
    for droid in (QWEN, DEEPSEEK):
        notes = " ".join(_NOTES[droid])
        assert "OpenCode server" in notes and "sandbox" in notes
    assert "free service" in " ".join(_NOTES[DEEPSEEK])


def test_what_it_says_and_does_goes_into_the_log(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [
        _part("ses_1", {"type": "text", "text": "CHECKING: the edge cases"}),
        _part("ses_1", {"type": "tool", "tool": "read",
                        "state": {"status": "pending"}}),
        _part("ses_1", {"type": "tool", "tool": "grep", "state": {"status": "error",
                                                                  "error": "no such file"}}),
        _idle("ses_1"),
    ]
    server.messages = [_message({"answer": "ok"})]
    work = tmp_path / "work"
    work.mkdir()
    opencode.ask(_role(), "hi", _FORMAT, folder=work,
                 log=RunLog(tmp_path / "run.log"), results=[])
    said = (tmp_path / "run.log").read_text(encoding="utf-8")
    # What it said is complete once it reaches for a tool, so it is said then, not twice.
    assert said.count("CHECKING: the edge cases") == 1
    assert "FAILED: grep: no such file" in said


def test_the_session_is_gone_even_when_the_agent_reported_an_error(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [_idle("ses_1")]
    server.messages = [_message(error={"name": "MessageAbortedError",
                                       "data": {"message": "Aborted"}})]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="stopped: Aborted"):
        opencode.ask(_role(), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])
    assert server.deleted == ["ses_1"]


def test_another_model_answering_is_not_taken_for_the_one_asked(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [_idle("ses_1")]
    server.messages = [_message({"answer": "x"}, model="some-other-model")]
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(AgentStopped, match="asked for qwen4-35b-a3b-nvfp4-basalt but "
                                           "some-other-model answered"):
        opencode.ask(_role(), "hi", _FORMAT, folder=work,
                     log=RunLog(tmp_path / "run.log"), results=[])


def test_a_droid_that_is_not_an_opencode_one_stops(server: PretendServer) -> None:
    with pytest.raises(AgentStopped, match="there is no OpenCode droid called Codex"):
        opencode.ask(_role(models="Codex"), "hi", _FORMAT, folder=Path("."),
                     log=RunLog(Path("run.log")), results=[])


# -- what the droid has, and what stops it ------------------------------------------------ #

def test_models_lists_what_the_server_has(server: PretendServer, setups: Path) -> None:
    _keep_qwen(setups)
    server.providers = [{"id": "astromech-qwen",
                         "models": {"zeta-1": {"name": "Zeta One"},
                                    _BASEALT: {"name": _BASEALT,
                                               "variants": {"low": {}, "high": {},
                                                            "ultra": {}}}}}]
    listed = opencode.models(QWEN)
    assert [one.value for one in listed] == [_BASEALT, "zeta-1"]  # sorted by name
    assert listed[0].name == _BASEALT  # the provider's own name, when it has one
    # Only the efforts a team can ask for, and only those the model declares.
    assert listed[0].efforts == ("low", "high", "ultra")
    assert listed[1].efforts == ()
    assert listed[1].name == "Zeta One"


def test_unknown_models_says_what_is_missing(server: PretendServer, setups: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    assert opencode.unknown_models(QWEN, [_BASEALT, "qwen-7b"]) == [
        "the OpenCode server has no model called qwen-7b for Qwen: it has " + _BASEALT]
    # If the server can't say, nothing is wrong yet: a call with such a model stops.
    server.down = True
    assert opencode.unknown_models(QWEN, ["qwen-7b"]) == []
    server.down = False
    server.providers = []
    assert opencode.unknown_models(QWEN, ["qwen-7b"]) == []


def test_not_ready_for_qwen_without_an_endpoint(server: PretendServer,
                                                setups: Path) -> None:
    # No setups file at all: Qwen needs an endpoint, a key and a model.
    assert opencode.not_ready(QWEN) == (
        "Qwen isn't set up. Give it an endpoint, a key and a model in the Droid setup, "
        "or pick another droid.")
    # DeepSeek needs nothing: it starts on the free tier.
    server.providers = [_deepseek_provider()]
    assert opencode.not_ready(DEEPSEEK) == ""


# -- the setups file itself ---------------------------------------------------------- #

def test_the_setups_file_keeps_what_is_there(tmp_path: Path) -> None:
    path = tmp_path / "setups.json"
    # Nothing kept yet: the defaults, DeepSeek on the free tier.
    assert read(path) == {"server": {"url": "http://127.0.0.1:4096", "password": ""},
                          "providers": {QWEN: {"endpoint": "", "key": "", "model": _BASEALT},
                                        DEEPSEEK: {"endpoint": "", "key": "", "model": _FREE}}}
    kept = checked({"providers": {QWEN: {"endpoint": _ENDPOINT, "key": _KEY,
                                         "model": _BASEALT}}}, read(path))
    write(path, kept)
    assert read(path)["providers"][QWEN] == {"endpoint": _ENDPOINT, "key": _KEY,
                                             "model": _BASEALT}
    # A press keeps what is there: a blank key keeps the one already there.
    assert checked({"providers": {QWEN: {"key": ""}}}, kept)["providers"][QWEN]["key"] == _KEY
    # So does a blank password.
    locked = checked({"server": {"url": "", "password": "s3cret"}}, kept)
    again = checked({"server": {"url": "http://other:1", "password": ""}}, locked)
    assert again["server"] == {"url": "http://other:1", "password": "s3cret"}
    # What isn't the shape of its kind is refused.
    with pytest.raises(SetupError, match="model isn't the name of a model"):
        checked({"providers": {QWEN: {"model": "not a model name"}}}, kept)
    with pytest.raises(SetupError, match="endpoint isn't one"):
        checked({"providers": {QWEN: {"endpoint": "ftp://x"}}}, kept)


@pytest.mark.skipif(os.name == "nt", reason="the folder's own permissions decide")
def test_only_its_owner_can_read_the_setups_file(tmp_path: Path) -> None:
    path = tmp_path / "setups.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o644)
    write(path, read(None))
    assert path.stat().st_mode & 0o777 == 0o600


def test_the_vendors_pick_the_opencode_droids(
        server: PretendServer, setups: Path, tmp_path: Path) -> None:
    _keep_qwen(setups)
    server.providers = [_qwen_provider()]
    server.events = [_idle("ses_1")]
    server.messages = [_message({"answer": "ok"},
                                tokens={"input": 100, "output": 50, "reasoning": 20,
                                        "cache": {"read": 500, "write": 30}})]
    work = tmp_path / "work"
    work.mkdir()
    used: list[int] = []
    answer = ask(_role(), "hi", _FORMAT, folder=work, log=RunLog(tmp_path / "run.log"),
                 used=used.append)
    assert answer == {"answer": "ok"}
    # The droids are wired like the others: the vendor asks, and the tokens are counted.
    assert VENDORS[QWEN] is not None and VENDORS[DEEPSEEK] is not None
    assert used == [200]  # input + cache creation + output, without what it read before
