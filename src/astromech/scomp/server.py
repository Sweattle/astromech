"""Serves the Scomp Trace page and the log's new lines, on this computer only.

The page asks for `/lines?from=<position>` about twice a second. That is the
only thing it can ask for: there is no address here that changes anything.
"""

from __future__ import annotations

import json
import re
import webbrowser
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..localpage import LocalPageHandler, LocalPageServer
from .reader import read_news

_HERE = Path(__file__).parent

_PAGES = {
    "/": ("page.html", "text/html; charset=utf-8"),
    "/page.css": ("page.css", "text/css; charset=utf-8"),
    "/page.js": ("page.js", "text/javascript; charset=utf-8"),
}

# Monaco, the editor the page shows the log in. These are all its files, found once, so
# no address can reach anything else.
_KINDS = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
          ".ttf": "font/ttf"}
_PAGES |= {
    f"/{file.relative_to(_HERE).as_posix()}": (file.relative_to(_HERE).as_posix(), _KINDS[file.suffix])
    for file in (_HERE / "monaco").rglob("*") if file.suffix in _KINDS
}

_PANEL_PARTS = _HERE.parent / "panel" / "parts"
_ARTWORK = {
    f"/parts/{name}": _PANEL_PARTS / name
    for name in ("frame-gunmetal.webp", "key.webp", "nameplate.webp", "plate.webp",
                 "readout.webp", "screen.webp")
}

# Each CLI's own stream, kept beside the log as <run id>.<name>.cli
_CLIS = ("claude-code", "codex", "grok", "gemini", "copilot")


class ScompServer(LocalPageServer):
    """Watches one log, or whichever one `log` names each time it is asked.

    With a `secret`, the page is only at /<secret>/, so another program on this
    computer can't read it by finding the port.

    `read` is for a log that is more than one file. It is given the position the page
    has, "0" or whatever it gave last, and gives what `/lines` answers."""

    def __init__(
        self, log: Path | Callable[[], Path], port: int = 0, secret: str = "",
        read: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(port, _Handler)
        self._log = log
        self.read = read
        self.prefix = f"/{secret}" if secret else ""

    @property
    def log(self) -> Path:
        return self._log if isinstance(self._log, Path) else self._log()

    @property
    def page_url(self) -> str:
        """The address that shows the page."""
        return f"{self.url}{self.prefix[1:]}/" if self.prefix else self.url


class _Handler(LocalPageHandler):
    server: ScompServer
    page_name = "Scomp Trace"
    # Monaco styles what it draws itself, and keeps its icon font inside its stylesheet.
    policy = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
              "font-src 'self' data:; worker-src 'self' blob:; frame-ancestors 'none'")

    def do_GET(self) -> None:
        if self.refuse_other_hosts():
            return
        address = urlsplit(self.path)
        path = address.path.removeprefix(self.server.prefix)
        if self.server.prefix and not address.path.startswith(f"{self.server.prefix}/"):
            path = ""
        if path in _PAGES:
            name, kind = _PAGES[path]
            self.send(200, kind, (_HERE / name).read_bytes())
        elif path in _ARTWORK:
            self.send(200, "image/webp", _ARTWORK[path].read_bytes())
        elif path == "/lines":
            position = parse_qs(address.query).get("from", ["0"])[0]
            if self.server.read is None:
                self._send_lines(self.server.log, position)
            else:
                self._send_read(self.server.read, position)
        elif path.startswith("/cli/") and path[5:] in _CLIS:
            beside = self.server.log.with_suffix(f".{path[5:]}.cli")
            self._send_lines(beside, parse_qs(address.query).get("from", ["0"])[0])
        else:
            self.send(404, "text/plain", b"Not found")

    def _send_read(self, read: Callable[[str], dict[str, Any]], position: str) -> None:
        if not re.fullmatch("[0-9]{1,15}(,[0-9]{1,15})?", position):
            self.send(400, "text/plain", b"from must be what the last answer gave")
            return
        try:
            answer = read(position)
        except Exception as error:  # noqa: BLE001 - the page says it has lost touch, and asks again
            self.send(500, "text/plain; charset=utf-8", f"cannot read the log: {error}".encode())
            return
        self.send(200, "application/json", json.dumps(answer).encode())

    def _send_lines(self, log: Path, position: str) -> None:
        if not (position.isascii() and position.isdigit() and len(position) < 16):
            self.send(400, "text/plain", b"from must be a whole number")
            return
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
