"""Takes a picture of the web page a finished run left, for the small monitor.

A page such as GitHub's can't be shown inside another page, so this asks the
Chrome or Edge already on the computer for a picture of it. The browser runs
without a window, in a new empty folder, so it is signed in to nothing and none
of the user's own tabs or cookies are used.
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path
from shutil import which

_SECONDS = 30.0
_MOST_BYTES = 5_000_000
_PNG = b"\x89PNG\r\n\x1a\n"

_WINDOWS = (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe")
_MAC = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
_LINUX = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
          "microsoft-edge")


class Pictures:
    """The picture of one address at a time, taken once, in the background."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._address = ""
        self._state = "none"
        self._picture: bytes | None = None

    def state(self, address: str) -> str:
        """"taking", "ready", or "none" if there can't be one. The first time an
        address is asked about, this starts taking its picture."""
        with self._lock:
            if address != self._address:
                self._address, self._picture = address, None
                self._state = "taking" if address.startswith("https://") else "none"
                if self._state == "taking":
                    threading.Thread(target=self._take, args=(address,), daemon=True).start()
            return self._state

    def ready(self) -> dict[str, str | None]:
        """The picture, in the form an <img> takes, and the address it is of."""
        with self._lock:
            if self._picture is None:
                return {"address": self._address, "picture": None}
            data = base64.b64encode(self._picture).decode("ascii")
            return {"address": self._address, "picture": f"data:image/png;base64,{data}"}

    def _take(self, address: str) -> None:
        picture = take_picture(address)
        with self._lock:
            if address == self._address:  # else the panel has moved on
                self._picture, self._state = picture, "ready" if picture else "none"


def take_picture(address: str) -> bytes | None:
    """A PNG of the page, or None if there is no browser or it didn't work."""
    browser = find_browser()
    if browser is None:
        return None
    # The browser can hold on to its files for a moment after it ends.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        file = Path(folder, "page.png")
        try:
            process = subprocess.Popen(
                [browser, "--headless=new", f"--user-data-dir={Path(folder, 'profile')}",
                 "--no-first-run", "--window-size=800,591", "--hide-scrollbars",
                 f"--screenshot={file}", address],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return None
        try:
            process.wait(_SECONDS)
        except subprocess.TimeoutExpired:
            _stop(process)
            return None
        try:
            if file.stat().st_size > _MOST_BYTES:
                return None
            data = file.read_bytes()
        except OSError:
            return None
    return data if data.startswith(_PNG) else None


def find_browser() -> str | None:
    """Chrome or Edge, where it is normally installed."""
    if sys.platform == "win32":
        # Not by name: Windows would look in the current folder first.
        folders = [os.environ.get(name) for name in
                   ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        return _first(Path(folder, place) for place in _WINDOWS for folder in folders if folder)
    if sys.platform == "darwin":
        return _first(Path(place) for place in _MAC)
    return next((found for name in _LINUX if (found := which(name))), None)


def _first(places: Iterable[Path]) -> str | None:
    return next((str(place) for place in places if place.is_file()), None)


def _stop(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":  # and the programs it started
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                       stdin=subprocess.DEVNULL, capture_output=True, check=False)
    process.kill()
    process.wait()
