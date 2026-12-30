"""Starting the panel with no terminal, and stopping it."""

from __future__ import annotations

import io
import json
import socket
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from astromech import cli
from astromech.panel import PanelServer, icon
from astromech.panel.browsers import FILE_NAME, Browsers

APP = Path("Astromech.lnk")


class _Board:
    def about(self) -> dict[str, Any]:
        return {}


@pytest.fixture
def browsers(tmp_path: Path) -> Browsers:
    return Browsers(tmp_path / FILE_NAME)


@pytest.fixture
def server(browsers: Browsers) -> Iterator[PanelServer]:
    with PanelServer(_Board(), browsers=browsers) as running:  # type: ignore[arg-type]
        thread = threading.Thread(target=running.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield running
        running.shutdown()
        thread.join()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What was opened: a link, or the app."""
    seen: list[str] = []
    monkeypatch.setattr("webbrowser.open", seen.append)
    monkeypatch.setattr(icon, "_open_file", lambda path: seen.append(str(path)))
    return seen


def _unused_port() -> int:
    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        return int(one.getsockname()[1])


def _never() -> None:
    raise AssertionError("it started a panel")


def _ui(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return cli.main(["ui", *argv], environ={}, stdout=out), out.getvalue()


@pytest.mark.io
def test_the_key_comes_from_signing_in_and_leaves_no_browser_behind(
    server: PanelServer, browsers: Browsers,
) -> None:
    assert icon.key_of(browsers, server.server_port) == server.key
    assert browsers.listing()[1] == []


@pytest.mark.io
def test_no_panel_has_no_key(browsers: Browsers) -> None:
    assert icon.key_of(browsers, _unused_port()) is None


@pytest.mark.io
def test_a_panel_with_other_records_is_left_alone(server: PanelServer, tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    others = Browsers(tmp_path / "other" / FILE_NAME)
    with pytest.raises(icon.IconError, match="other records"):
        icon.key_of(others, server.server_port)
    with pytest.raises(icon.IconError, match="other records"):
        icon.stop(others, server.server_port)
    assert others.listing()[1] == []


@pytest.mark.io
def test_the_app_opens_only_if_a_browser_can_sign_in(
    server: PanelServer, browsers: Browsers, opened: list[str],
) -> None:
    link = server.private_url
    icon.open_panel(browsers, server.server_port, _never, APP)
    browsers.remember("ab" * 32)
    icon.open_panel(browsers, server.server_port, _never, None)
    icon.open_panel(browsers, server.server_port, _never, APP)
    assert opened == [link, link, str(APP)]


def test_the_panel_is_started_if_it_is_not_running(
    browsers: Browsers, opened: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys: list[str | None] = [None, "k"]
    started: list[bool] = []
    monkeypatch.setattr(icon, "key_of", lambda *_: keys.pop(0))
    icon.open_panel(browsers, 5, lambda: started.append(True), None)
    assert started == [True] and opened == ["http://127.0.0.1:5/#k"]


@pytest.mark.io
def test_stop_closes_the_panel(tmp_path: Path, browsers: Browsers) -> None:
    server = PanelServer(_Board(), browsers=browsers)  # type: ignore[arg-type]

    def serve() -> None:
        with server:
            server.serve_forever(poll_interval=0.01)

    thread = threading.Thread(target=serve)
    thread.start()
    stop = ("--stop", f"--port={server.server_port}", f"--sqlite-path={tmp_path / 's.db'}")
    code, text = _ui(*stop)
    thread.join(timeout=10)
    assert code == 0 and "The panel is closed" in text and not thread.is_alive()
    code, text = _ui(*stop)
    assert code == 0 and "isn't running" in text


@pytest.mark.io
def test_closing_needs_the_key(server: PanelServer) -> None:
    assert icon._ask(server.server_port, "/close", {}, "wrong")[0] == 403
    assert icon._ask(server.server_port, "/challenge", {})[0] == 200


@pytest.mark.io
def test_a_panel_that_cannot_start_says_why(tmp_path: Path) -> None:
    with pytest.raises(icon.IconError, match="there is no folder"):
        icon.start_hidden(["ui", f"--sets={tmp_path / 'none'}",
                           f"--sqlite-path={tmp_path / 's.db'}"],
                          _unused_port(), tmp_path / icon.LOG_NAME)


@pytest.mark.parametrize(("said", "reason"), [
    (json.dumps({"message": "the port is taken"}), "the port is taken"),
    ("Traceback: no module", "Traceback: no module"),
    ("", "the panel closed without saying why"),
])
def test_the_reason_is_what_the_panel_said(tmp_path: Path, said: str, reason: str) -> None:
    log = tmp_path / "log"
    log.write_text(said, encoding="utf-8")
    assert icon._reason(log) == reason


def test_the_installed_app_is_found_by_its_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert icon.installed_app(32187) is None
    programs = tmp_path / "Microsoft/Windows/Start Menu/Programs"
    (programs / "Chrome Apps").mkdir(parents=True)
    (programs / "Astromech.lnk").write_bytes("--app-id=another".encode("utf-16-le"))
    assert icon.installed_app(32187) is None
    ours = programs / "Chrome Apps" / "Astromech.lnk"
    # The id that Chrome gave the panel when it was installed.
    ours.write_bytes(b"\0" + "--app-id=hipeikohlkfbpidphcncnojnfccddinb".encode("utf-16-le"))
    assert icon.installed_app(32187) == ours


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """The arguments of each icon that was asked for."""
    icons: list[list[str]] = []

    def make(arguments: Sequence[str]) -> None:
        icons.append(list(arguments))

    monkeypatch.setattr(icon, "make_icon", make)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("astromech.panel.serve", _never)
    monkeypatch.setenv("ASTROMECH_DROID_CONNECTIONS", "")  # put back after the test
    monkeypatch.chdir(tmp_path)
    return icons


@pytest.mark.parametrize("option", ["--desktop-icon", "--desk"])
def test_the_icon_opens_what_the_command_would(
    made: list[list[str]], tmp_path: Path, option: str,
) -> None:
    code, text = _ui("--runbook=samples.cli.hello:runbook", option, "--resource", "demo",
                     "--sqlite-path=s.db")
    assert code == 0 and "on your desktop" in text
    assert made == [["ui", "--runbook=samples.cli.hello:runbook", "--resource", "demo",
                     "--sqlite-path=s.db", "--store=sqlite",
                     f"--sqlite-path={tmp_path / 's.db'}", "--resource=demo", "--from-icon"]]


@pytest.mark.parametrize("argv", [
    ("--runbook=no.such:runbook",),
    ("--runbook=samples.cli.hello:runbook", "--port=5"),
])
def test_no_icon_is_made_for_something_that_would_not_open(
    made: list[list[str]], argv: tuple[str, ...],
) -> None:
    assert _ui(*argv, "--desktop-icon")[0] == cli.EXIT_USAGE
    assert made == []


def test_the_icon_shows_what_went_wrong(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    shown: list[str] = []

    def broken(*_: object) -> None:
        raise icon.IconError("the port is taken")

    monkeypatch.setattr(icon, "open_panel", broken)
    monkeypatch.setattr(icon, "show_error", shown.append)
    assert _ui("--from-icon", f"--sqlite-path={tmp_path / 's.db'}")[0] == cli.EXIT_USAGE
    assert shown == ["the port is taken"]


# `astromech ui` when a panel is already running

LINK = "http://127.0.0.1:32187/#k"


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[int]:
    """The port of each panel that was started, with one already running."""
    ports: list[int] = []
    monkeypatch.setattr(icon, "running", lambda *_: LINK, raising=False)
    monkeypatch.setattr("astromech.panel.serve", lambda _board, port, *_: ports.append(port))
    monkeypatch.setenv("ASTROMECH_DROID_CONNECTIONS", "")  # put back after the test
    monkeypatch.chdir(tmp_path)  # it has no sets folder
    return ports


def test_the_panel_that_is_running_is_opened(served: list[int], opened: list[str]) -> None:
    code, text = _ui()
    assert code == 0 and "already running" in text and LINK in text
    assert opened == [LINK] and served == []


def test_no_browser_only_prints_where_the_running_panel_is(
    served: list[int], opened: list[str],
) -> None:
    code, text = _ui("--no-browser")
    assert code == 0 and LINK in text
    assert opened == [] and served == []


def test_a_runbook_is_not_swapped_for_what_the_running_panel_has(
    served: list[int], opened: list[str],
) -> None:
    code, text = _ui("--runbook=samples.cli.hello:runbook")
    assert code == cli.EXIT_USAGE
    assert "already running" in text and "--stop" in text and "--port 0" in text
    assert opened == [] and served == []


def test_a_port_that_is_asked_for_starts_another_panel(
    served: list[int], opened: list[str],
) -> None:
    assert _ui("--runbook=samples.cli.hello:runbook", "--port=0")[0] == 0
    assert served == [0] and opened == []


def test_boxes_with_no_runbook_are_still_refused(served: list[int], opened: list[str]) -> None:
    assert _ui("--resource=demo")[0] == cli.EXIT_USAGE
    assert opened == [] and served == []


@pytest.mark.io
def test_only_our_own_panel_counts_as_running(
    server: PanelServer, browsers: Browsers, tmp_path: Path,
) -> None:
    assert icon.running(browsers, server.server_port) == server.private_url
    (tmp_path / "other").mkdir()
    others = tmp_path / "other" / FILE_NAME
    assert icon.running(Browsers(others), server.server_port) is None


@pytest.mark.io
def test_looking_for_a_panel_leaves_no_file_when_none_is_running(
    browsers: Browsers, tmp_path: Path,
) -> None:
    assert icon.running(browsers, _unused_port()) is None
    assert not list(tmp_path.iterdir())
