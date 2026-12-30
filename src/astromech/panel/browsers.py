"""The browsers the panel remembers, and how one signs in to be given the key.

A browser signs a number that works once with a secret it shared when it was remembered.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import math
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..groups import replace_file

FILE_NAME = "panel-browsers.json"
WAIT_SECONDS = 60  # how long a number works
MOST_WAITING = 8  # how many numbers wait at a time
KEPT_SECONDS = 30 * 24 * 60 * 60  # how long a browser is kept without signing in


class Browsers:
    def __init__(
        self, path: Path, clock: Callable[[], float] = time.monotonic,
        today: Callable[[], float] = time.time,
    ) -> None:
        self._path, self._clock, self._today = path, clock, today
        self._lock = threading.Lock()
        self._new_panel = secrets.token_hex(16)  # used until the file has one
        self._waiting: dict[str, float] = {}  # number -> when it was made, oldest first

    def listing(self) -> tuple[str, list[str]]:
        """This panel's id, and the ids of the browsers it remembers."""
        with self._lock:
            try:
                panel, browsers = self._load()
            except OSError:
                return self._new_panel, []
            return panel, list(browsers)

    def remember(self, secret: str) -> dict[str, str]:
        with self._lock:
            panel, browsers = self._load()
            browser = secrets.token_hex(16)
            browsers[browser] = {"secret": secret, "seen": self._today()}
            self._write(panel, browsers)
        return {"panel": panel, "browser": browser}

    def forget(self, browser: str) -> None:
        with self._lock:
            panel, browsers = self._load()
            if browsers.pop(browser, None) is not None:
                self._write(panel, browsers)

    def forget_all(self) -> None:
        with self._lock:
            try:
                self._path.stat()
            except FileNotFoundError:
                return
            try:
                panel = self._read()[0]
            except OSError:
                panel = self._new_panel
            self._write(panel, {})

    def challenge(self) -> dict[str, str]:
        with self._lock:
            try:
                panel = self._load()[0]
            except OSError:
                panel = self._new_panel
            while len(self._waiting) >= MOST_WAITING:
                del self._waiting[next(iter(self._waiting))]
            number = secrets.token_hex(32)
            self._waiting[number] = self._clock()
        return {"panel": panel, "number": number}

    def sign_in(self, browser: object, number: object, proof: object) -> bool:
        with self._lock:
            # A number is used up by the first try, right or wrong.
            made = self._waiting.pop(number, None) if isinstance(number, str) else None
            if made is None or self._clock() - made > WAIT_SECONDS:
                return False
            if not (isinstance(browser, str) and isinstance(proof, str) and proof.isascii()):
                return False
            try:
                panel, browsers = self._load()
            except OSError:
                return False
            entry = browsers.get(browser)
            if entry is None:
                return False
            # The page's JSON.stringify of the three gives the same bytes.
            signed = json.dumps([panel, browser, number], separators=(",", ":")).encode()
            expected = hmac.new(bytes.fromhex(entry["secret"]), signed, "sha256").hexdigest()
            if not hmac.compare_digest(proof, expected):
                return False
            entry["seen"] = self._today()
            with contextlib.suppress(OSError):
                self._write(panel, browsers)
        return True

    def _load(self) -> tuple[str, dict[str, Any]]:
        """What the file has, less the browsers that have been away too long."""
        panel, browsers = self._read()
        current = {browser: entry for browser, entry in browsers.items()
                   if self._today() - entry["seen"] <= KEPT_SECONDS}
        if len(current) != len(browsers):
            with contextlib.suppress(OSError):
                self._write(panel, current)
        return panel, current

    def _read(self) -> tuple[str, dict[str, Any]]:
        """A missing or damaged file has no browsers. One that can't be read raises."""
        try:
            kept = json.loads(self._path.read_text(encoding="utf-8"))
            panel, browsers = kept["panel"], kept["browsers"]
            if not (isinstance(panel, str) and re.fullmatch(r"[0-9a-f]{32}", panel)):
                raise ValueError("no panel id")
            return panel, {
                browser: entry for browser, entry in browsers.items()
                if re.fullmatch(r"[0-9a-f]{64}", entry["secret"])
                and math.isfinite(entry["seen"])}
        except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError,
                OverflowError, RecursionError):
            return self._new_panel, {}

    def _write(self, panel: str, browsers: dict[str, Any]) -> None:
        replace_file(self._path, json.dumps({"panel": panel, "browsers": browsers}),
                     private=True)
