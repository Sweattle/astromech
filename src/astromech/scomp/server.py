"""Serves the Scomp Trace page and the log's new lines, on this computer only.

The page asks for `/lines?from=<position>` about twice a second. That is the
only thing it can ask for: there is no address here that changes anything.
"""

from __future__ import annotations

import json
import webbrowser
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ..localpage import LocalPageHandler, LocalPageServer
from .reader import read_news

_HERE = Path(__file__).parent

_PAGES = {
    "/": ("page.html", "text/html; charset=utf-8"),
    "/page.css": ("page.css", "text/css; charset=utf-8"),
    "/page.js": ("page.js", "text/javascript; charset=utf-8"),
}


class ScompServer(LocalPageServer):
    """Watches one log."""

    def __init__(self, log: Path, port: int = 0) -> None:
        super().__init__(port, _Handler)
        self.log = log


class _Handler(LocalPageHandler):
    server: ScompServer
    page_name = "Scomp Trace"

    def do_GET(self) -> None:
        if self.refuse_other_hosts():
            return
        address = urlsplit(self.path)
        if address.path in _PAGES:
            name, kind = _PAGES[address.path]
            self.send(200, kind, (_HERE / name).read_bytes())
        elif address.path == "/lines":
            self._send_lines(parse_qs(address.query).get("from", ["0"])[0])
        else:
            self.send(404, "text/plain", b"Not found")

    def _send_lines(self, position: str) -> None:
        if not (position.isascii() and position.isdigit() and len(position) < 16):
            self.send(400, "text/plain", b"from must be a whole number")
            return
        log = self.server.log
        try:
            news = read_news(log, int(position))
        except OSError as error:
            self.send(500, "text/plain; charset=utf-8", f"cannot read {log}: {error}".encode())
            return
        answer = {"log": str(log), **asdict(news)}
        self.send(200, "application/json", json.dumps(answer).encode())


def watch(log: Path, port: int, open_browser: bool, say: Callable[[str], None]) -> None:
    """Serve the page until Ctrl+C."""
    with ScompServer(log, port) as server:
        say(f"Scomp Trace is watching {log}")
        if not log.exists():
            say("That file isn't there yet. Lines will show up once a run starts writing it.")
        say(f"Open {server.url}  (Ctrl+C to stop; the run carries on)")
        if open_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            say("Scomp Trace stopped")
