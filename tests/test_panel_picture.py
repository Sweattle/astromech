"""The picture on the panel's small monitor. No test starts a real browser."""

from __future__ import annotations

import base64
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from astromech.panel import picture
from astromech.panel.picture import Pictures, find_browser, take_picture

PAGE = "https://example.com/pull/7"
PNG = b"\x89PNG\r\n\x1a\nthe rest"


def _wait(pictures: Pictures, address: str) -> str:
    for thread in threading.enumerate():
        if thread is not threading.current_thread() and thread.daemon:
            thread.join(5)
    return pictures.state(address)


def test_a_picture_is_taken_once(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    go = threading.Event()

    def take(address: str) -> bytes:
        asked.append(address)
        go.wait(5)
        return PNG

    monkeypatch.setattr(picture, "take_picture", take)
    pictures = Pictures()
    assert pictures.ready()["picture"] is None
    assert pictures.state(PAGE) == pictures.state(PAGE) == "taking"
    assert pictures.ready() == {"address": PAGE, "picture": None}
    go.set()
    assert _wait(pictures, PAGE) == "ready"
    assert pictures.ready()["picture"] == (
        "data:image/png;base64," + base64.b64encode(PNG).decode())
    assert asked == [PAGE]


def test_a_late_picture_of_the_last_page_is_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    go = threading.Event()

    def take(address: str) -> bytes | None:
        if address == PAGE:
            go.wait(5)
            return PNG
        return None

    monkeypatch.setattr(picture, "take_picture", take)
    pictures = Pictures()
    pictures.state(PAGE)
    pictures.state(PAGE + "7")
    go.set()
    assert _wait(pictures, PAGE + "7") == "none"
    assert pictures.ready() == {"address": PAGE + "7", "picture": None}


def test_only_https_pages_are_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(picture, "take_picture", lambda address: pytest.fail("it was opened"))
    for address in ("http://example.com", "file:///secrets.txt", "--version"):
        assert Pictures().state(address) == "none"


@pytest.mark.io
@pytest.mark.parametrize(("script", "wanted"), [
    (f"open(file, 'wb').write({PNG!r})", PNG),
    ("open(file, 'wb').write(b'<html>')", None),
    ("pass", None),
    ("import time; time.sleep(60)", None),
])
def test_what_the_browser_makes_is_checked(
    monkeypatch: pytest.MonkeyPatch, script: str, wanted: bytes | None,
) -> None:
    start = subprocess.Popen
    commands: list[list[str]] = []

    def pretend(command: list[str], **options: Any) -> subprocess.Popen[bytes]:
        if command[0] != "browser":  # stopping it, on Windows
            stop: subprocess.Popen[bytes] = start(command, **options)
            return stop
        commands.append(command)
        file = next(part for part in command if part.startswith("--screenshot="))
        browser: subprocess.Popen[bytes] = start(
            [sys.executable, "-c", f"file = {file.partition('=')[2]!r}\n{script}"], **options)
        return browser

    monkeypatch.setattr(picture, "find_browser", lambda: "browser")
    monkeypatch.setattr(picture, "_SECONDS", 1.5 if "sleep" in script else 30)
    monkeypatch.setattr(subprocess, "Popen", pretend)
    assert take_picture(PAGE) == wanted
    [command] = commands
    assert command[-1] == PAGE
    profile = next(part for part in command if part.startswith("--user-data-dir="))
    assert not Path(profile.partition("=")[2]).exists()  # nothing is left behind


def test_no_browser_means_no_picture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("PATH", "PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setattr(picture, "_MAC", ())
    assert find_browser() is None
    assert take_picture(PAGE) is None
