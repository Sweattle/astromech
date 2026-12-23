"""Serves the panel's page and takes its button presses, on this computer only.

A press can start real work, so everything but the page's own files needs a key
made when the panel starts. It is in the address after `#`, which a browser
never sends to a server, and the page sends it back in a header no other website
can set.
"""

from __future__ import annotations

import json
import re
import secrets
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..localpage import LocalPageHandler, LocalPageServer
from .driver import Driver, Refused

_HERE = Path(__file__).parent
_KEY_HEADER = "X-Astromech-Key"
_MOST_BYTES = 1_000_000

_PAGES = {
    "/": ("page.html", "text/html; charset=utf-8"),
    "/page.css": ("page.css", "text/css; charset=utf-8"),
    "/page.js": ("page.js", "text/javascript; charset=utf-8"),
    **{f"/parts/{part.name}": (f"parts/{part.name}", "image/webp")
       for part in (_HERE / "parts").glob("*.webp")},
}


class PanelServer(LocalPageServer):
    def __init__(self, driver: Driver, port: int = 0) -> None:
        super().__init__(port, _Handler)
        self.driver = driver
        self.key = secrets.token_urlsafe(32)

    @property
    def private_url(self) -> str:
        """The address that works the buttons."""
        return f"{self.url}#{self.key}"


class _Handler(LocalPageHandler):
    server: PanelServer
    page_name = "The Astromech panel"

    def do_GET(self) -> None:
        if self.refuse_other_hosts():
            return
        address = urlsplit(self.path)
        if address.path in _PAGES:
            name, kind = _PAGES[address.path]
            self.send(200, kind, (_HERE / name).read_bytes())
        elif address.path not in ("/about", "/now"):
            self.send(404, "text/plain", b"Not found")
        elif self._has_key():
            driver = self.server.driver
            if address.path == "/about":
                self._answer(driver.about)
            else:
                asked = parse_qs(address.query)
                log, position = asked.get("log", [""])[0], asked.get("from", ["0,0"])[0]
                numbers = re.fullmatch(r"([0-9]{1,15}),([0-9]{1,15})", position)
                if numbers is None:
                    self._say(400, "from must be two whole numbers")
                    return
                after = int(numbers[1]), int(numbers[2])
                self._answer(lambda: {**driver.now(), "log": driver.lines(log, after)})

    def do_POST(self) -> None:
        # Read it even if it will be refused. Hanging up on an unread request
        # can lose the answer that says why.
        body = self._body()
        if self.refuse_other_hosts() or not self._has_key():
            return
        # Browsers say which site a press came from.
        origin = self.headers.get("Origin")
        if origin is not None and origin not in [f"http://{h}" for h in self.own_hosts()]:
            self._say(403, "The panel only takes presses from its own page")
            return
        if body is None:
            self._say(400, "That is not something the panel's page sends")
            return
        press = self._press(urlsplit(self.path).path, body)
        if press is None:
            self._say(400, "That is not something the panel's page sends")
            return
        self._answer(press)

    def _press(self, path: str, body: dict[str, Any]) -> Callable[[], object] | None:
        driver = self.server.driver
        run_id, stage = body.get("run_id"), body.get("stage")
        inputs, resource = body.get("inputs"), body.get("resource")
        if path == "/start":
            if (isinstance(resource, str) and isinstance(inputs, dict)
                    and all(isinstance(value, str) for value in inputs.values())):
                return lambda: driver.start(inputs, resource)
        elif isinstance(run_id, str):
            if path == "/carry-on":
                return lambda: driver.carry_on(run_id)
            if path == "/approve" and isinstance(stage, str):
                return lambda: driver.approve(run_id, stage)
            if path == "/new":
                return lambda: driver.new(run_id)
        return None

    def _has_key(self) -> bool:
        """False if the key was missing or wrong, and the request was answered."""
        given = self.headers.get(_KEY_HEADER, "")
        if secrets.compare_digest(given.encode(), self.server.key.encode()):
            return True
        self._say(403, "Open the panel with the address it printed when it started")
        return False

    def _body(self) -> dict[str, Any] | None:
        length = self.headers.get("Content-Length", "")
        if not (length.isascii() and length.isdigit() and int(length) <= _MOST_BYTES):
            self.close_connection = True  # what it sent is still unread
            return None
        try:
            body = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError):
            return None
        return body if isinstance(body, dict) else None

    def _answer(self, work: Callable[[], object]) -> None:
        try:
            answer = work()
        except Refused as refused:
            self._say(409, str(refused))
        except Exception as error:  # the store can't be read, say
            self._say(500, f"{type(error).__name__}: {error}")
        else:
            self.send(200, "application/json", json.dumps(answer).encode())

    def _say(self, status: int, message: str) -> None:
        self.send(status, "application/json", json.dumps({"message": message}).encode())


def serve(driver: Driver, port: int, open_browser: bool, say: Callable[[str], None]) -> None:
    """Serve the panel until Ctrl+C."""
    with PanelServer(driver, port) as server:
        say(f"The panel is at {server.private_url}")
        say("Keep that address to yourself: it can start and approve runs. "
            "Ctrl+C closes the panel; a run that is going carries on.")
        if open_browser:
            webbrowser.open(server.private_url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            say("The panel is closed")
