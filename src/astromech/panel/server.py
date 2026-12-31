"""Serves the panel's page and takes its button presses, on this computer only.

A press can start real work, so everything but the page's own files needs a key
made when the panel starts. It is in the address after `#`, which a browser
never sends to a server, and the page sends it back in a header no other website
can set. A browser that the panel remembers can sign in to be given the key.
"""

from __future__ import annotations

import errno
import json
import re
import secrets
import socket
import sys
import threading
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..localpage import LocalPageHandler, LocalPageServer
from ..scomp import ScompServer
from .board import Board
from .browsers import Browsers
from .driver import Refused
from .limits import DROIDS

_HERE = Path(__file__).parent
_KEY_HEADER = "X-Astromech-Key"
_MOST_BYTES = 1_000_000
_WITHOUT_KEY = ("/challenge", "/sign-in")  # how a page with no key gets it

_PAGES = {
    "/": ("page.html", "text/html; charset=utf-8"),
    "/page.css": ("page.css", "text/css; charset=utf-8"),
    "/droidhold.css": ("droidhold.css", "text/css; charset=utf-8"),
    "/hologram.js": ("hologram.js", "text/javascript; charset=utf-8"),
    "/droidmachine.js": ("droidmachine.js", "text/javascript; charset=utf-8"),
    "/droidhologram.js": ("droidhologram.js", "text/javascript; charset=utf-8"),
    "/droidhold.js": ("droidhold.js", "text/javascript; charset=utf-8"),
    "/connection.js": ("connection.js", "text/javascript; charset=utf-8"),
    "/modelpicker.css": ("modelpicker.css", "text/css; charset=utf-8"),
    "/modelpicker.js": ("modelpicker.js", "text/javascript; charset=utf-8"),
    "/bay.css": ("bay.css", "text/css; charset=utf-8"),
    "/bay.js": ("bay.js", "text/javascript; charset=utf-8"),
    "/spider.js": ("spider.js", "text/javascript; charset=utf-8"),
    "/remember.js": ("remember.js", "text/javascript; charset=utf-8"),
    "/page.js": ("page.js", "text/javascript; charset=utf-8"),
    "/splash.js": ("splash.js", "text/javascript; charset=utf-8"),
    "/app.webmanifest": ("app.webmanifest", "application/manifest+json"),
    "/worker.js": ("worker.js", "text/javascript; charset=utf-8"),
    "/away.html": ("away.html", "text/html; charset=utf-8"),
    "/away.css": ("away.css", "text/css; charset=utf-8"),
    "/away.js": ("away.js", "text/javascript; charset=utf-8"),
    **{f"/parts/{part.name}": (f"parts/{part.name}", kind)
       for ending, kind in (("webp", "image/webp"), ("png", "image/png"), ("mp3", "audio/mpeg"),
                            ("wav", "audio/wav"))
       for part in (_HERE / "parts").glob(f"*.{ending}")},
}


class PanelServer(LocalPageServer):
    def __init__(
        self, board: Board, port: int = 0, browsers: Browsers | None = None,
        usual_port: int | None = None,
    ) -> None:
        # Set first: a port that is taken closes the server from inside the next line.
        self._trace: ScompServer | None = None
        self._tracing = threading.Lock()
        # Read once, so an update while the panel is open can't give the page a mix of old and new.
        self.pages = {path: (kind, (_HERE / name).read_bytes()) for path, (name, kind) in _PAGES.items()}
        super().__init__(port, _Handler)
        self.board = board
        self.key = secrets.token_urlsafe(32)
        self.browsers = browsers
        self.usual = self.server_port == usual_port

    def remembering(self) -> dict[str, Any]:
        """What the page needs to offer to remember it."""
        if self.browsers is None:
            return {"usual": False, "panel": "", "browsers": []}
        panel, browsers = self.browsers.listing()
        return {"usual": self.usual, "panel": panel, "browsers": browsers}

    def scomp_url(self) -> str:
        """Where Scomp Trace shows the current run. It starts the first time it's asked
        for, and follows the panel from one run to the next."""
        with self._tracing:
            if self._trace is None:
                self._trace = ScompServer(
                    lambda: self.board.trace_log() or Path("no-run-yet"),
                    secret=secrets.token_urlsafe(16), read=self.board.trace)
                threading.Thread(target=self._trace.serve_forever, daemon=True).start()
            return self._trace.page_url

    def close_soon(self) -> None:
        """Stop serving, once the press that asked for it has had its answer."""
        threading.Timer(0.2, self.shutdown).start()

    def server_close(self) -> None:
        with self._tracing:
            if self._trace is not None:
                self._trace.shutdown()
                self._trace.server_close()
                self._trace = None
        super().server_close()

    def server_bind(self) -> None:
        # On Windows another program could ask to share this port, and be sent the
        # key. This keeps the port to the panel.
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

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
        if address.path in self.server.pages:
            self.send(200, *self.server.pages[address.path])
        elif address.path not in ("/about", "/now", "/sets", "/files", "/shown",
                                  "/picture", "/image", "/limits", "/models", "/checks",
                                  "/connection", "/remembering"):
            self.send(404, "text/plain", b"Not found")
        elif self._has_key():
            board = self.server.board
            asked = parse_qs(address.query)
            if address.path == "/remembering":
                self._answer(self.server.remembering)
            elif address.path == "/about":
                self._answer(board.about)
            elif address.path == "/sets":
                self._answer(board.sets)
            elif address.path == "/picture":  # only ever the page a run left
                self._answer(board.pictures.ready)
            elif address.path == "/image":
                given = asked.get("id", [""])[0]
                if not re.fullmatch(r"[0-9]{1,15}", given):
                    self._say(400, "id must be a whole number")
                    return
                self._answer(lambda: board.image(int(given)))
            elif address.path == "/limits":
                ai = asked.get("of", [""])[0]
                self._answer(lambda: board.limits.of(ai))
            elif address.path == "/models":
                ai = asked.get("of", [""])[0]
                self._answer(lambda: board.models(ai))
            elif address.path == "/checks":  # it never waits for them
                again = asked.get("ask") == ["1"]
                self._answer(lambda: board.checks(again))
            elif address.path == "/connection":
                droid = asked.get("of", [""])[0]
                self._answer(lambda: board.connection(droid))
            elif address.path == "/files":
                name = asked.get("parameter", [""])[0]
                self._answer(lambda: board.files(name))
            elif address.path == "/shown":
                typed = asked.get("typed", [""])[0]
                self._answer(lambda: board.shown(typed))
            else:
                log, position = asked.get("log", [""])[0], asked.get("from", ["0,0"])[0]
                numbers = re.fullmatch(r"([0-9]{1,15}),([0-9]{1,15})", position)
                if numbers is None:
                    self._say(400, "from must be two whole numbers")
                    return
                after = int(numbers[1]), int(numbers[2])
                self._answer(lambda: {**board.now(), "log": board.lines(log, after)})

    def do_POST(self) -> None:
        # Read it even if it will be refused. Hanging up on an unread request
        # can lose the answer that says why.
        body = self._body()
        if self.refuse_other_hosts():
            return
        path = urlsplit(self.path).path
        if path in _WITHOUT_KEY:
            self._sign_in(path, body)
            return
        if not self._has_key():
            return
        # Browsers say which site a press came from.
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self._own_origins():
            self._say(403, "The panel only takes presses from its own page")
            return
        if body is None:
            self._say(400, "That is not something the panel's page sends")
            return
        press = self._press(path, body)
        if press is None:
            self._say(400, "That is not something the panel's page sends")
            return
        self._answer(press)

    def _own_origins(self) -> list[str]:
        return [f"http://{h}" for h in self.own_hosts()]

    def _sign_in(self, path: str, body: dict[str, Any] | None) -> None:
        # Unlike a press, these have no key, so they must say they came from the page.
        if self.headers.get("Origin") in self._own_origins():
            if body is None:
                self._say(400, "That is not something the panel's page sends")
                return
            browsers = self.server.browsers
            if browsers is not None:
                if path == "/challenge":
                    self._answer(browsers.challenge)
                    return
                if browsers.sign_in(body.get("browser"), body.get("number"), body.get("proof")):
                    self._answer(lambda: {"key": self.server.key})
                    return
        self._say(403, "The panel didn't sign this browser in")

    def _press(self, path: str, body: dict[str, Any]) -> Callable[[], object] | None:
        board = self.server.board
        run_id, stage = body.get("run_id"), body.get("stage")
        parameters, resource = body.get("parameters"), body.get("resource")
        page, at, name = body.get("page"), body.get("at"), body.get("name")
        if path == "/scomp":
            return lambda: {"url": self.server.scomp_url()}
        if path == "/close":
            return self.server.close_soon
        browsers = self.server.browsers
        secret, browser = body.get("secret"), body.get("browser")
        if (path == "/remember" and browsers is not None and isinstance(secret, str)
                and re.fullmatch(r"[0-9a-f]{64}", secret)):
            return lambda: browsers.remember(secret)
        if path == "/forget" and browsers is not None and isinstance(browser, str):
            return lambda: browsers.forget(browser)
        if path == "/pick" and isinstance(name, str):
            return lambda: board.pick(name)
        droid, crew = body.get("droid"), body.get("crew")
        if (path == "/keep-crew" and isinstance(droid, str) and droid in DROIDS
                and isinstance(crew, str)):
            return lambda: board.keep_crew(droid, crew)
        given, model = body.get("given"), body.get("model")
        if (path == "/connect" and isinstance(droid, str) and isinstance(given, dict)
                and all(isinstance(text, str) for text in given.values())):
            return lambda: board.connect(droid, given)
        if path == "/choose-model" and isinstance(droid, str) and isinstance(model, str):
            return lambda: board.choose_model(droid, model)
        version, number = body.get("version"), body.get("id")
        if type(version) is int:
            if path == "/delete-group" and type(number) is int:
                return lambda: board.delete_group(version, number)
            variables, image, use = body.get("variables"), body.get("image"), body.get("use")
            if (path == "/save-group" and isinstance(name, str)
                    and (number is None or type(number) is int)
                    and isinstance(variables, list) and all(map(_is_pair, variables))
                    and (image is None or _is_image(image)) and (use is None or _is_use(use))):
                return lambda: board.save_group(
                    version, number, name, [(one, value) for one, value in variables],
                    image, use)
        elif type(page) is int:
            if path == "/new-job":
                return lambda: board.new_job(page)
            if path == "/choose" and type(at) is int:
                return lambda: board.choose(page, at)
            if path == "/environment" and isinstance(name, str):
                return lambda: board.use(page, name)
            if (path == "/start" and isinstance(resource, str) and isinstance(parameters, dict)
                    and all(isinstance(value, str) for value in parameters.values())):
                return lambda: board.start(page, parameters, resource)
        elif isinstance(run_id, str):
            # Asked for at the press: with no runbook showing, it says so.
            if path == "/carry-on":
                return lambda: board.driver.carry_on(run_id)
            if path == "/pause":
                return lambda: board.driver.pause(run_id)
            if path == "/keep-going":
                return lambda: board.driver.keep_going(run_id)
            read = body.get("read")
            if path == "/approve" and isinstance(stage, str) and isinstance(read, str | None):
                return lambda: board.driver.approve(run_id, stage, read)
            if path == "/new":
                return lambda: board.driver.new(run_id)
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


def _is_pair(given: object) -> bool:
    """Whether it is a variable's name and value."""
    return (isinstance(given, list) and len(given) == 2
            and all(isinstance(text, str) for text in given))


def _is_image(given: object) -> bool:
    """Whether it says what to do with a group's image: one thing."""
    if not isinstance(given, dict) or len(given) != 1:
        return False
    return (isinstance(given.get("data"), str) or type(given.get("copy")) is int
            or given.get("remove") is True)


def _is_use(given: object) -> bool:
    """Whether it says what a group is for in a set."""
    return (isinstance(given, dict) and given.keys() == {"set", "used", "runbook"}
            and isinstance(given["set"], str) and isinstance(given["used"], bool)
            and isinstance(given["runbook"], str | None))


def _open(
    board: Board, port: int, say: Callable[[str], None], or_any: bool,
    browsers: Browsers | None, usual_port: int | None,
) -> PanelServer:
    try:
        return PanelServer(board, port, browsers, usual_port)
    except OSError as error:
        # Windows says "not allowed" for a port that a program has to itself.
        if error.errno not in (errno.EADDRINUSE, errno.EACCES):
            raise
        if not or_any:
            raise OSError(f"port {port} is taken or not allowed. Give another --port, "
                          "or leave it off") from error
    server = PanelServer(board, 0, browsers, usual_port)
    say(f"Port {port} is taken, so the panel is using port {server.server_port} this time. "
        "If that is another panel, `astromech ui --stop` closes it.")
    return server


def serve(
    board: Board, port: int, open_browser: bool, say: Callable[[str], None],
    or_any: bool = False, browsers: Browsers | None = None, usual_port: int | None = None,
) -> None:
    """Serve the panel until Ctrl+C. `or_any` uses any free port if `port` is taken."""
    with _open(board, port, say, or_any, browsers, usual_port) as server:
        say(f"The panel is at {server.private_url}")
        say("Keep that address to yourself: it can start and approve runs. "
            "Ctrl+C closes the panel; a run that is going carries on.")
        if open_browser:
            webbrowser.open(server.private_url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            say("The panel is closed")
