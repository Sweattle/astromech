"""Remembering a browser, so a page can sign in without the private link."""

from __future__ import annotations

import hmac
import io
import json
import secrets
import threading
from collections.abc import Iterator
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest

from astromech.cli import main
from astromech.panel import PanelServer
from astromech.panel.browsers import FILE_NAME, KEPT_SECONDS, MOST_WAITING, Browsers

pytestmark = pytest.mark.io


class _Board:
    def about(self) -> dict[str, Any]:
        return {}


class _Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def server(tmp_path: Path, clock: _Clock) -> Iterator[PanelServer]:
    browsers = Browsers(tmp_path / FILE_NAME, clock=clock, today=clock)
    with PanelServer(_Board(), browsers=browsers) as running:  # type: ignore[arg-type]
        thread = threading.Thread(target=running.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield running
        running.shutdown()
        thread.join()


def _ask(
    server: PanelServer, path: str, body: object = None, *, origin: str | None = "own",
    key: str = "", method: str = "POST",
) -> tuple[int, bytes]:
    headers = {"X-Astromech-Key": key}
    if origin == "own":
        origin = f"http://127.0.0.1:{server.server_port}"
    if origin is not None:
        headers["Origin"] = origin
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        connection.request(method, path, headers=headers,
                           body=None if body is None else json.dumps(body))
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


def _remember(server: PanelServer) -> tuple[bytes, dict[str, str]]:
    secret = secrets.token_bytes(32)
    status, said = _ask(server, "/remember", {"secret": secret.hex()}, key=server.key)
    assert status == 200
    return secret, json.loads(said)


def _proof(server: PanelServer, secret: bytes, browser: str) -> dict[str, str]:
    """What the page sends to sign in, with a new number."""
    asked = json.loads(_ask(server, "/challenge", {})[1])
    signed = json.dumps([asked["panel"], browser, asked["number"]], separators=(",", ":"))
    return {"browser": browser, "number": asked["number"],
            "proof": hmac.new(secret, signed.encode(), "sha256").hexdigest()}


def _refusal(server: PanelServer) -> tuple[int, bytes]:
    return _ask(server, "/sign-in", {})


def test_a_remembered_browser_is_given_the_key(server: PanelServer) -> None:
    secret, kept = _remember(server)
    status, said = _ask(server, "/challenge", {})
    assert status == 200 and server.key.encode() not in said
    status, said = _ask(server, "/sign-in", _proof(server, secret, kept["browser"]))
    assert status == 200 and json.loads(said) == {"key": server.key}


def test_a_wrong_secret_an_unknown_browser_and_a_used_number_are_refused_alike(
    server: PanelServer,
) -> None:
    secret, kept = _remember(server)
    refused = _refusal(server)
    assert refused[0] == 403
    assert _ask(server, "/sign-in", _proof(server, b"x" * 32, kept["browser"])) == refused
    assert _ask(server, "/sign-in", _proof(server, secret, "0" * 32)) == refused
    once = _proof(server, secret, kept["browser"])
    assert _ask(server, "/sign-in", once)[0] == 200
    assert _ask(server, "/sign-in", once) == refused
    wrong_first = _proof(server, secret, kept["browser"])
    assert _ask(server, "/sign-in", {**wrong_first, "proof": "café"}) == refused
    assert _ask(server, "/sign-in", wrong_first) == refused


def test_a_number_works_for_a_minute(server: PanelServer, clock: _Clock) -> None:
    secret, kept = _remember(server)
    late = _proof(server, secret, kept["browser"])
    clock.now += 61
    assert _ask(server, "/sign-in", late) == _refusal(server)


def test_only_so_many_numbers_wait(server: PanelServer) -> None:
    secret, kept = _remember(server)
    first = _proof(server, secret, kept["browser"])
    for _ in range(MOST_WAITING):
        _ask(server, "/challenge", {})
    assert _ask(server, "/sign-in", first) == _refusal(server)


def test_a_browser_away_for_30_days_is_forgotten(
    server: PanelServer, clock: _Clock, tmp_path: Path,
) -> None:
    secret, kept = _remember(server)
    for _ in range(2):  # each sign-in starts the 30 days again
        clock.now += KEPT_SECONDS - 1
        assert _ask(server, "/sign-in", _proof(server, secret, kept["browser"]))[0] == 200
    clock.now += KEPT_SECONDS + 1
    assert _ask(server, "/sign-in", _proof(server, secret, kept["browser"])) == _refusal(server)
    assert json.loads((tmp_path / FILE_NAME).read_text(encoding="utf-8"))["browsers"] == {}


@pytest.mark.parametrize("origin", [None, "null", "http://example.com"])
def test_signing_in_needs_the_panels_own_origin(server: PanelServer, origin: str | None) -> None:
    secret, kept = _remember(server)
    refused = _refusal(server)
    assert _ask(server, "/challenge", {}, origin=origin) == refused
    proof = _proof(server, secret, kept["browser"])
    assert _ask(server, "/sign-in", proof, origin=origin) == refused


def test_remembering_and_forgetting_need_the_key_and_32_bytes(server: PanelServer) -> None:
    secret, kept = _remember(server)
    assert _ask(server, "/remember", {"secret": secret.hex()})[0] == 403
    assert _ask(server, "/forget", {"browser": kept["browser"]})[0] == 403
    for bad in ("ab" * 31, "ab" * 33, "zz" * 32, 7):
        assert _ask(server, "/remember", {"secret": bad}, key=server.key)[0] == 400


def test_forgetting_one_browser_leaves_the_others(server: PanelServer) -> None:
    secret, gone = _remember(server)
    other_secret, other = _remember(server)
    assert _ask(server, "/forget", {"browser": gone["browser"]}, key=server.key)[0] == 200
    assert _ask(server, "/sign-in", _proof(server, secret, gone["browser"])) == _refusal(server)
    assert _ask(server, "/sign-in", _proof(server, other_secret, other["browser"]))[0] == 200


def test_the_command_forgets_every_browser_of_an_open_panel(
    server: PanelServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)  # it has no runbook and no sets folder
    secret, kept = _remember(server)
    out = io.StringIO()
    argv = ["ui", "--forget-browsers", f"--sqlite-path={tmp_path / 's.db'}"]
    assert main(argv, environ={}, stdout=out) == 0, out.getvalue()
    assert _ask(server, "/sign-in", _proof(server, secret, kept["browser"])) == _refusal(server)
    assert _remember(server)[1]["panel"] == kept["panel"]

    (tmp_path / FILE_NAME).unlink()
    (tmp_path / FILE_NAME).mkdir()  # it can't be changed
    assert main(argv, environ={}, stdout=io.StringIO()) != 0


def test_the_panels_id_outlasts_a_restart(tmp_path: Path) -> None:
    first = Browsers(tmp_path / FILE_NAME).remember("ab" * 32)
    assert Browsers(tmp_path / FILE_NAME).listing() == (first["panel"], [first["browser"]])


@pytest.mark.parametrize("damage", ["not json", "[]", '{"panel": 1, "browsers": {}}', None])
def test_a_bad_file_does_not_stop_the_key_from_working(
    server: PanelServer, tmp_path: Path, damage: str | None,
) -> None:
    if damage is None:
        (tmp_path / FILE_NAME).mkdir()  # it can't be read
    else:
        (tmp_path / FILE_NAME).write_text(damage, encoding="utf-8")
    assert _ask(server, "/about", key=server.key, method="GET")[0] == 200
    status, said = _ask(server, "/remembering", key=server.key, method="GET")
    assert status == 200 and json.loads(said)["browsers"] == []
    assert _ask(server, "/challenge", {})[0] == 200
