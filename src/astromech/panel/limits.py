"""How much of your limits with each AI is used, from the tools themselves.

No question uses any tokens, and none reads how you signed in. Codex, Grok and Gemini
answer in JSON. Claude Code answers in words, so if those words change there is no
answer: the panel says so and never guesses.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_KEEP_SECONDS = 60  # an answer is used again for this long
_WAIT_SECONDS = 30
_WINDOWS = {300: "5 hours", 10080: "Week"}  # minutes, as Codex gives them
# Other parts can come before when it resets, such as "day 1 of 7".
_CLAUDE_USED = re.compile(r": (\d+)% used(?: · (?!resets )[^·\n]+)*(?: · resets (.+))?")
_CLAUDE_LINES = (("5 hours", re.compile(r"^Current session\b(.*)$", re.M)),
                 ("Week", re.compile(r"^Current week \(all models\)(.*)$", re.M)))

# name, used (percent) and resets (a moment in milliseconds, or None). `used` is None for
# a limit the account has but the panel can't read. One it doesn't have is left out.
Limit = dict[str, Any]


class Limits:
    """Asks at most once a minute, however often the page does."""

    def __init__(self, readers: Mapping[str, Callable[[], list[Limit]]] | None = None) -> None:
        self._readers = readers if readers is not None else READERS
        self._locks = {name: threading.Lock() for name in self._readers}
        self._known: dict[str, tuple[float, list[Limit]]] = {}

    def of(self, name: str) -> dict[str, list[Limit]]:
        """An empty list means nobody knows."""
        if name not in self._readers:
            return {"limits": []}
        with self._locks[name]:
            asked, limits = self._known.get(name, (None, []))
            if asked is None or time.monotonic() - asked > _KEEP_SECONDS:
                try:
                    limits = self._readers[name]()
                except (OSError, ValueError, LookupError, TypeError, AttributeError,
                        subprocess.SubprocessError):
                    limits = []
                self._known[name] = time.monotonic(), limits
            return {"limits": limits}


def find_codex() -> tuple[str, ...] | None:
    """The codex command, or None. Its Windows app doesn't put it on the path."""
    if found := shutil.which("codex"):
        return (found,)
    folder = Path(os.environ.get("LOCALAPPDATA", ""), "OpenAI", "Codex", "bin")
    if os.name != "nt" or not folder.is_dir():
        return None
    newest = sorted(folder.glob("*/codex.exe"), key=lambda path: path.stat().st_mtime)
    return (str(newest[-1]),) if newest else None


def _read_codex() -> list[Limit]:
    codex = find_codex()
    return ask_codex(codex) if codex else []


def ask_codex(codex: Sequence[str]) -> list[Limit]:
    said = _codex_says(codex, "account/rateLimits/read")
    return from_codex(said["rateLimits"]) if said else []


def codex_models(codex: Sequence[str]) -> list[str]:
    """The models this person can use, or none if Codex can't say. It uses no tokens."""
    try:
        said = _codex_says(codex, "model/list", {"includeHidden": True})
        return [str(one["model"]) for one in said["data"]] if said else []
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _codex_says(
    codex: Sequence[str], method: str, params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask Codex's own server, which is started for this one question. Empty if it ends
    without an answer."""
    with subprocess.Popen(
            [*codex, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=_environment("OPENAI", "CODEX"), cwd=tempfile.gettempdir(),
            text=True, encoding="utf-8", errors="replace", **_no_window()) as process:
        assert process.stdin is not None and process.stdout is not None
        too_long = threading.Timer(_WAIT_SECONDS, process.kill)
        too_long.start()
        try:
            def send(message: dict[str, Any]) -> None:
                assert process.stdin is not None
                process.stdin.write(json.dumps(message) + "\n")
                process.stdin.flush()

            send({"id": 1, "method": "initialize",
                  "params": {"clientInfo": {"name": "astromech", "version": "1"}}})
            for line in process.stdout:
                said = json.loads(line)
                if said.get("id") == 1:
                    send({"method": "initialized"})
                    send({"id": 2, "method": method, **({"params": params} if params else {})})
                elif said.get("id") == 2:
                    result: dict[str, Any] = said["result"]
                    return result
        finally:
            too_long.cancel()
            process.kill()
    return {}


def from_codex(said: Mapping[str, Any]) -> list[Limit]:
    limits, unknown = [], False
    for window in (said.get("primary"), said.get("secondary")):
        if window and window["windowDurationMins"] in _WINDOWS:
            resets = window.get("resetsAt")
            limits.append({"name": _WINDOWS[window["windowDurationMins"]],
                           "used": round(window["usedPercent"]),
                           "resets": resets * 1000 if resets else None})
        elif window:
            unknown = True  # a length the panel has no bar for
    if unknown:
        known = {limit["name"] for limit in limits}
        limits += [_unread(name) for name in _WINDOWS.values() if name not in known]
    return limits


def _unread(name: str) -> Limit:
    return {"name": name, "used": None, "resets": None}


def _read_claude() -> list[Limit]:
    claude = shutil.which("claude")
    return ask_claude((claude,)) if claude else []


def ask_claude(claude: Sequence[str]) -> list[Limit]:
    """`/usage` is answered by Claude Code itself: no model is asked."""
    done = subprocess.run(
        [*claude, "-p", "/usage", "--output-format", "json", "--tools", "",
         "--strict-mcp-config", "--no-session-persistence"],
        env=_environment("CLAUDE", "ANTHROPIC"), cwd=tempfile.gettempdir(),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=_WAIT_SECONDS, check=False, **_no_window())
    return from_claude(json.loads(done.stdout)["result"], datetime.now())


def from_claude(said: str, now: datetime) -> list[Limit]:
    limits = []
    for name, line in _CLAUDE_LINES:
        if not (found := line.search(said)):
            continue
        if used := _CLAUDE_USED.fullmatch(found[1].rstrip()):
            limits.append({"name": name, "used": int(used[1]),
                           "resets": _moment(used[2] or "", now)})
        else:
            limits.append(_unread(name))
    return limits


def _moment(said: str, now: datetime) -> float | None:
    """"Dec 25, 4:20pm (America/Los_Angeles)", which is this computer's own time. It can
    give the year too: "Jan 1, 2027, 12pm"."""
    day = re.sub(r"\s*\(.*\)$", "", said)
    for layout in ("%b %d, %Y, %I:%M%p", "%b %d, %Y, %I%p"):
        try:
            return datetime.strptime(day, layout).timestamp() * 1000
        except ValueError:
            continue
    for layout in ("%Y %b %d, %I:%M%p", "%Y %b %d, %I%p"):
        try:
            at = datetime.strptime(f"{now.year} {day}", layout)
        except ValueError:
            continue
        if at < now - timedelta(days=30):  # it is next year's
            at = at.replace(year=now.year + 1)
        return at.timestamp() * 1000
    return None


def find_grok() -> tuple[str, ...] | None:
    """The grok command, or None. Its installer doesn't always put it on the path."""
    found = shutil.which("grok") or shutil.which("grok", path=str(Path.home() / ".grok" / "bin"))
    return (found,) if found else None


def _read_grok() -> list[Limit]:
    grok = find_grok()
    return ask_grok(grok) if grok else []


def ask_grok(grok: Sequence[str]) -> list[Limit]:
    done = subprocess.run(
        [*grok, "usage", "--json"],
        env=_environment("GROK", "XAI") | {"GROK_DISABLE_AUTOUPDATER": "1"},
        cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=_WAIT_SECONDS, check=False, **_no_window())
    return from_grok(json.loads(done.stdout))


def from_grok(said: Mapping[str, Any]) -> list[Limit]:
    """Grok has one limit for the whole plan."""
    name = {"weekly": "Week", "monthly": "Month"}.get(said["period"])
    if said["status"] != "ok" or name is None:
        return []
    used, resets = said.get("usedPercent"), said.get("resetsAt")
    return [_unread(name) if used is None else {
        "name": name, "used": round(used),
        "resets": datetime.fromisoformat(resets).timestamp() * 1000 if resets else None}]


def find_gemini() -> tuple[str, ...] | None:
    """The agy command, or None. Its Windows installer doesn't always put it on the path."""
    found = (shutil.which("agy") or shutil.which(
        "agy", path=str(Path(os.environ.get("LOCALAPPDATA", ""), "agy", "bin"))))
    return (found,) if found else None


def _read_gemini() -> list[Limit]:
    agy = find_gemini()
    return ask_gemini(agy) if agy else []


def ask_gemini(agy: Sequence[str]) -> list[Limit]:
    done = subprocess.run(
        [*agy, "usage", "--json"], env=_environment("AGY", "ANTIGRAVITY", "GEMINI", "GOOGLE"),
        cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=_WAIT_SECONDS, check=False, **_no_window())
    return from_gemini(json.loads(done.stdout)["command"]["data"])


def from_gemini(said: Mapping[str, Any]) -> list[Limit]:
    """agy says how much is left. Claude's models have limits of their own there."""
    [group] = [group for group in said["groups"] if group["name"] == "Gemini Models"]
    buckets = {bucket["window"]: bucket for bucket in group["buckets"]}
    limits = []
    for window, name in (("5h", "5 hours"), ("weekly", "Week")):
        if bucket := buckets.get(window):
            left, resets = bucket.get("remaining_fraction"), bucket.get("reset_time")
            limits.append(_unread(name) if left is None else {
                "name": name, "used": round((1 - left) * 100),
                "resets": datetime.fromisoformat(resets).timestamp() * 1000 if resets else None})
    return limits


def _environment(*without: str) -> dict[str, str]:
    """Without settings that change who is signed in, as the desktop apps set."""
    return {name: value for name, value in os.environ.items()
            if name in ("CODEX_HOME", "GROK_HOME") or not name.startswith(without)}


def _no_window() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


# The AIs the panel has a droid for, by the value a runbook's `models` parameter has.
READERS: dict[str, Callable[[], list[Limit]]] = {
    "ClaudeCode": _read_claude, "Codex": _read_codex, "Grok": _read_grok,
    "Gemini": _read_gemini}
