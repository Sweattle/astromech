"""Serves the Scomp Trace page and the log's new lines, on this computer only.

The page asks for `/lines?from=<position>` about twice a second. That is the
only thing it can ask for: there is no address here that changes anything.
"""

from __future__ import annotations

import json
import sys
import webbrowser
from collections.abc import Callable
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .reader import read_news

_HERE = Path(__file__).parent
_ONLY_ME = "127.0.0.1"  # other computers can't connect to this address

_PAGES = {
    "/": ("page.html", "text/html; charset=utf-8"),
    "/page.css": ("page.css", "text/css; charset=utf-8"),
    "/page.js": ("page.js", "text/javascript; charset=utf-8"),
}


class ScompServer(ThreadingHTTPServer):
    """Watches one log. Port 0 means any free port; `url` says which it got."""

    daemon_threads = True
    # On Windows, reusing an address would let two programs share one port.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, log: Path, port: int = 0) -> None:
        super().__init__((_ONLY_ME, port), _Handler)
        self.log = log

    @property
    def url(self) -> str:
        return f"http://{_ONLY_ME}:{self.server_port}/"


class _Handler(BaseHTTPRequestHandler):
    server: ScompServer

    def do_GET(self) -> None:
        # A website could point its own name at 127.0.0.1 to read the log
        # through your browser. The Host header would still have that name.
        port = self.server.server_port
        if self.headers.get("Host") not in (f"{_ONLY_ME}:{port}", f"localhost:{port}"):
            self._send(403, "text/plain", b"Scomp Trace only answers this computer")
            return

        address = urlsplit(self.path)
        if address.path in _PAGES:
            name, kind = _PAGES[address.path]
            self._send(200, kind, (_HERE / name).read_bytes())
        elif address.path == "/lines":
            self._send_lines(parse_qs(address.query).get("from", ["0"])[0])
        else:
            self._send(404, "text/plain", b"Not found")

    def _send_lines(self, position: str) -> None:
        if not (position.isascii() and position.isdigit() and len(position) < 16):
            self._send(400, "text/plain", b"from must be a whole number")
            return
        log = self.server.log
        try:
            news = read_news(log, int(position))
        except OSError as error:
            self._send(500, "text/plain; charset=utf-8", f"cannot read {log}: {error}".encode())
            return
        answer = {"log": str(log), **asdict(news)}
        self._send(200, "application/json", json.dumps(answer).encode())

    def _send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # The page may only use its own files, so text in a log can't load anything.
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Say nothing. Two lines a second would fill the terminal."""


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
