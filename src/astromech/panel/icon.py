"""The panel without a terminal: a desktop icon that starts it out of sight, and a way to
stop it. Only Windows has the icon so far.

Whoever runs this can read the file the panel keeps its browsers in. So to get the key it
is remembered as a browser for a moment, signs in like any other, and is forgotten.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable, Sequence
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any

from ..localpage import ONLY_ME
from .browsers import Browsers

LOG_NAME = "panel-start.log"
_START_SECONDS = 60
_STOP_SECONDS = 10
_PICTURE = Path(__file__).parent / "parts" / "app-icon.ico"
_MAKE_ICON = """
$ErrorActionPreference = 'Stop'
$file = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Astromech.lnk'
$link = (New-Object -ComObject WScript.Shell).CreateShortcut($file)
if ((Test-Path -LiteralPath $file) -and $link.Arguments -notmatch '--from-icon|--app-id=') {
    [Console]::Error.Write("there is already something else called Astromech on the desktop")
    exit 1
}
$link.TargetPath = $env:ICON_PROGRAM
$link.Arguments = $env:ICON_ARGUMENTS
$link.WorkingDirectory = $env:ICON_FOLDER
$link.IconLocation = $env:ICON_PICTURE
$link.Description = 'Starts Astromech and opens it'
$link.Save()
"""


class IconError(Exception):
    """What went wrong, in words for the person."""


def _ask(port: int, path: str, body: dict[str, Any], key: str = "") -> tuple[int, Any]:
    connection = HTTPConnection(ONLY_ME, port, timeout=5)
    try:
        connection.request("POST", path, json.dumps(body), {
            "Origin": f"http://{ONLY_ME}:{port}", "X-Astromech-Key": key})
        answer = connection.getresponse()
        text = answer.read()
        try:
            return answer.status, json.loads(text)
        except ValueError:
            return answer.status, None
    finally:
        connection.close()


def key_of(browsers: Browsers, port: int) -> str | None:
    """The key of the panel on this port, or None if nothing is there.

    Raises:
        IconError: Something else has the port, or a panel that keeps other records.
    """
    other = IconError(f"port {port} is in use by another program, or by a panel with "
                      "other records. Close that one first")
    secret = secrets.token_bytes(32)
    try:
        # First, as this is also what gives a new panel the id that both sides sign with.
        ours = browsers.remember(secret.hex())["browser"]
    except OSError as exc:
        raise IconError(f"the panel's browsers could not be read: {exc}") from exc
    try:
        status, asked = _ask(port, "/challenge", {})
        if status != 200 or not isinstance(asked, dict):
            raise other
        number = asked.get("number")
        signed = json.dumps([asked.get("panel"), ours, number], separators=(",", ":")).encode()
        status, given = _ask(port, "/sign-in", {
            "browser": ours, "number": number,
            "proof": hmac.new(secret, signed, "sha256").hexdigest()})
    except ConnectionRefusedError:
        return None
    except (OSError, HTTPException) as exc:
        raise other from exc
    finally:
        browsers.forget(ours)
    if status != 200 or not isinstance(given, dict) or not isinstance(given.get("key"), str):
        raise other
    key: str = given["key"]
    return key


def running(browsers: Browsers, port: int) -> str | None:
    """The link to the panel on this port, or None if ours isn't there."""
    with socket.socket() as one:
        # Trying to have the port says at once if it's free. Connecting is slow on Windows.
        one.setsockopt(socket.SOL_SOCKET, _HAVE_IT, 1)
        try:
            one.bind((ONLY_ME, port))
        except OSError:
            pass
        else:
            return None
    try:
        key = key_of(browsers, port)
    except IconError:
        return None
    return key and _link(port, key)


def _link(port: int, key: str) -> str:
    return f"http://{ONLY_ME}:{port}/#{key}"


def stop(browsers: Browsers, port: int) -> bool:
    """Close the panel on this port. False if none is running. Runs carry on."""
    key = key_of(browsers, port)
    if key is None:
        return False
    try:
        status, _ = _ask(port, "/close", {}, key)
        if status != 200:
            raise IconError("that panel is from an older Astromech, which can't be closed "
                            "this way. Sign out of this computer, or restart it")
        until = time.monotonic() + _STOP_SECONDS
        while time.monotonic() < until:
            _ask(port, "/challenge", {})
            time.sleep(0.1)
    except (OSError, HTTPException):
        return True  # it has gone
    raise IconError("the panel hasn't closed")


def open_panel(
    browsers: Browsers, port: int, start: Callable[[], None], app: Path | None,
) -> None:
    """Start the panel if it isn't running, then show it: in the app if there is one that
    can sign in by itself, or else in the browser, with the key."""
    key = key_of(browsers, port)
    if key is None:
        start()
        key = key_of(browsers, port)
        if key is None:
            raise IconError("the panel closed as soon as it had started")
    if app is not None and browsers.listing()[1]:
        _open_file(app)
    else:
        webbrowser.open(_link(port, key))


def start_hidden(arguments: Sequence[str], port: int, log: Path) -> None:
    """Start the panel with no window, and wait until it answers."""
    # --json keeps the panel's link, which has its key in it, out of the log.
    argv = [_PYTHON, "-m", "astromech", *arguments,
            f"--port={port}", "--no-browser", "--json"]
    with log.open("wb") as said:
        # Not pythonw.exe: each program the panel started would then open a window.
        panel = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=said,
                                 stderr=subprocess.STDOUT, creationflags=_NO_WINDOW)
    until = time.monotonic() + _START_SECONDS
    while time.monotonic() < until:
        try:
            _ask(port, "/challenge", {})
            return
        except (OSError, HTTPException):
            if panel.poll() is not None:
                raise IconError(_reason(log)) from None
        time.sleep(0.2)
    raise IconError(f"the panel hasn't answered after {_START_SECONDS} seconds. "
                    f"What it said is in {log}")


def _reason(log: Path) -> str:
    said = log.read_text(encoding="utf-8", errors="replace").strip()
    try:
        return str(json.loads(said)["message"])
    except (ValueError, KeyError, TypeError):
        return said[-900:] or "the panel closed without saying why"


def installed_app(port: int) -> Path | None:
    """The Start menu's shortcut to the panel, if Chrome or Edge installed it as an app."""
    # Both make an app's id from its address: the first half of a hash, as letters a to p.
    address = f"http://{ONLY_ME}:{port}/".encode()
    half = hashlib.sha256(hashlib.sha256(address).digest()).hexdigest()[:32]
    app = "--app-id=" + "".join(chr(ord("a") + int(digit, 16)) for digit in half)
    programs = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs"
    for found in sorted(programs.rglob("Astromech*.lnk")):
        try:
            if app.encode("utf-16-le") in found.read_bytes():
                return found
        except OSError:
            continue
    return None


def make_icon(arguments: Sequence[str]) -> None:
    """Put an icon on the desktop that runs `astromech` with these arguments, from here."""
    program = Path(sys.executable).with_name("pythonw.exe")
    if not program.is_file():
        raise IconError(f"there is no {program}, which the icon needs")
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _MAKE_ICON],
        capture_output=True, text=True, errors="replace", creationflags=_NO_WINDOW,
        env={**os.environ, "ICON_PROGRAM": str(program),
             "ICON_ARGUMENTS": subprocess.list2cmdline(["-m", "astromech", *arguments]),
             "ICON_FOLDER": os.getcwd(), "ICON_PICTURE": f"{_PICTURE},0"})
    if done.returncode:
        raise IconError(done.stderr.strip()[-900:] or "Windows didn't say why")


if sys.platform == "win32":
    import ctypes

    _NO_WINDOW = subprocess.CREATE_NO_WINDOW
    _HAVE_IT = socket.SO_EXCLUSIVEADDRUSE  # as the panel does
    # The icon runs pythonw.exe, and the panel needs the one beside it.
    _PYTHON = str(Path(sys.executable).with_name("python.exe"))

    def _open_file(path: Path) -> None:
        os.startfile(path)

    def show_error(text: str) -> None:
        """The icon has no terminal to say it in."""
        ctypes.windll.user32.MessageBoxW(None, text, "Astromech didn't start", 0x10)
else:
    _NO_WINDOW = 0
    _HAVE_IT = socket.SO_REUSEADDR  # or a panel that has just closed looks like one
    _PYTHON = sys.executable

    def _open_file(path: Path) -> None:
        raise NotImplementedError("only Windows has the icon")

    def show_error(text: str) -> None:
        raise NotImplementedError("only Windows has the icon")
