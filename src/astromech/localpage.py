"""What the pages Astromech serves have in common: they answer this computer only.

Scomp Trace and the panel both build on these two classes.
"""

from __future__ import annotations

import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ONLY_ME = "127.0.0.1"  # other computers can't connect to this address


class LocalPageServer(ThreadingHTTPServer):
    """Port 0 means any free port; `url` says which it got."""

    daemon_threads = True
    # A page asks for all its files at once, and the usual 5 waiting is too few on Windows.
    request_queue_size = 64
    # On Windows, reusing an address would let two programs share one port.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, port: int, handler: type[LocalPageHandler]) -> None:
        super().__init__((ONLY_ME, port), handler)

    @property
    def url(self) -> str:
        return f"http://{ONLY_ME}:{self.server_port}/"


class LocalPageHandler(BaseHTTPRequestHandler):
    server: LocalPageServer
    page_name = "This page"

    def own_hosts(self) -> tuple[str, str]:
        port = self.server.server_port
        return f"{ONLY_ME}:{port}", f"localhost:{port}"

    def refuse_other_hosts(self) -> bool:
        """True if the request was refused, and answered.

        A website could point its own name at 127.0.0.1 to reach the page
        through your browser. The Host header would still have that name."""
        if self.headers.get("Host") in self.own_hosts():
            return False
        self.send(403, "text/plain", f"{self.page_name} only answers this computer".encode())
        return True

    def send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        # The page may only use its own files, so text in a log can't load anything.
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Say nothing. A page that asks for news all the time would fill the terminal."""
