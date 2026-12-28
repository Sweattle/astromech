"""How much of your limits with each AI is used, from the tools themselves.

No question uses any tokens, and none reads how you signed in. Codex, Copilot, Grok and Gemini
answer in JSON. Claude Code answers in words, so if those words change there is no
answer: the panel says so and never guesses.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..processtree import ProcessTree, ask_program
from .kept import Kept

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
        self._kept = Kept()

    def of(self, name: str) -> dict[str, Sequence[Limit]]:
        """An empty list means nobody knows."""
        read = self._readers.get(name)
        return {"limits": self._kept.of(name, read) if read else []}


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


def codex_models(codex: Sequence[str]) -> list[dict[str, Any]]:
    """What Codex says of each model this person can use, or none if it can't say. It uses
    no tokens."""
    try:
        said = _codex_says(codex, "model/list", {"includeHidden": True})
        return [one for one in said["data"] if one["model"]] if said else []
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _codex_says(
    codex: Sequence[str], method: str, params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask Codex's own server, which is started for this one question. Empty if it ends
    without an answer."""
    # All of it is ended: `codex` can be a .cmd file, and the server is what that starts.
    tree = ProcessTree([*codex, "app-server"], cwd=Path(tempfile.gettempdir()),
                       env=_environment("OPENAI", "CODEX"), stdin=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, hidden=True)
    with tree.process as process:
        too_long = threading.Timer(_WAIT_SECONDS, tree.kill)
        try:
            too_long.start()
            assert process.stdin is not None and process.stdout is not None

            def send(message: dict[str, Any]) -> None:
                assert process.stdin is not None
                process.stdin.write(json.dumps(message).encode() + b"\n")
                process.stdin.flush()

            send({"id": 1, "method": "initialize",
                  "params": {"clientInfo": {"name": "astromech", "version": "1"}}})
            for line in process.stdout:
                said = json.loads(line.decode("utf-8", "replace"))
                if said.get("id") == 1:
                    send({"method": "initialized"})
                    send({"id": 2, "method": method, **({"params": params} if params else {})})
                elif said.get("id") == 2:
                    result: dict[str, Any] = said["result"]
                    return result
        finally:
            too_long.cancel()
            tree.kill()
    return {}


def _says(command: Sequence[str], environment: Mapping[str, str]) -> Any:
    """The JSON that a tool answers one question with."""
    return json.loads(ask_program(command, env=environment, seconds=_WAIT_SECONDS,
                                  cwd=Path(tempfile.gettempdir())).stdout)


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
    said = _says([*claude, "-p", "/usage", "--output-format", "json", "--tools", "",
                  "--strict-mcp-config", "--no-session-persistence"],
                 _environment("CLAUDE", "ANTHROPIC"))
    return from_claude(said["result"], datetime.now())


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
    return from_grok(_says([*grok, "usage", "--json"],
                           _environment("GROK", "XAI") | {"GROK_DISABLE_AUTOUPDATER": "1"}))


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
    said = _says([*agy, "usage", "--json"],
                 _environment("AGY", "ANTIGRAVITY", "GEMINI", "GOOGLE"))
    return from_gemini(said["command"]["data"])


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


def _read_copilot() -> list[Limit]:
    copilot = find_copilot()
    return ask_copilot(copilot) if copilot else []


def ask_copilot(copilot: Sequence[str]) -> list[Limit]:
    return from_copilot(copilot_says(copilot, "account.getQuota"))


def find_copilot() -> tuple[str, ...] | None:
    found = shutil.which("copilot")
    return (found,) if found else None


def copilot_says(copilot: Sequence[str], method: str) -> dict[str, Any]:
    """One metadata question to the CLI's server, as with Codex. No model is asked."""
    tree = ProcessTree([*copilot, "--headless", "--stdio", "--no-auto-update", "--log-level", "none"],
                       cwd=Path(tempfile.gettempdir()), env=copilot_environment(),
                       stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, hidden=True)
    with tree.process as process:
        too_long = threading.Timer(_WAIT_SECONDS, tree.kill)
        try:
            too_long.start()
            assert process.stdin is not None and process.stdout is not None
            raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}).encode()
            process.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw)
            process.stdin.flush()
            while True:
                length = 0
                while line := process.stdout.readline():
                    if line in (b"\r\n", b"\n"):
                        break
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                if not 0 < length <= 16_000_000:
                    return {}
                said = json.loads(process.stdout.read(length))
                if said.get("id") == 1:
                    result = said.get("result")
                    return result if isinstance(result, dict) else {}
        finally:
            too_long.cancel()
            tree.kill()


def copilot_environment() -> dict[str, str]:
    return {name: value for name, value in _environment(
        "COPILOT", "GITHUB_COPILOT", "CLAUDE", "ANTHROPIC").items()
            if name.upper() not in ("GH_TOKEN", "GITHUB_TOKEN")} | {
        "COPILOT_AUTO_UPDATE": "false", "COPILOT_PLUGIN_DIR_ONLY": "true",
        "COPILOT_DISABLE_LOGIN_SHELL_ENV": "true",
    }


def from_copilot(said: Mapping[str, Any]) -> list[Limit]:
    snapshot = said.get("quotaSnapshots", {}).get("premium_interactions")
    if not isinstance(snapshot, dict) or snapshot.get("isUnlimitedEntitlement"):
        return []
    left, resets = snapshot.get("remainingPercentage"), snapshot.get("resetDate")
    used = round(100 - left) if isinstance(left, (int, float)) and not isinstance(left, bool) else None
    return [{"name": "Month", "used": used,
             "resets": datetime.fromisoformat(resets).timestamp() * 1000 if resets else None}]


def _environment(*without: str) -> dict[str, str]:
    """Without settings that change who is signed in, as the desktop apps set."""
    return {name: value for name, value in os.environ.items()
            if name in ("CODEX_HOME", "GROK_HOME", "COPILOT_HOME") or not name.startswith(without)}


# The AIs the panel has a droid for, by the value a runbook's `models` parameter has.
READERS: dict[str, Callable[[], list[Limit]]] = {
    "ClaudeCode": _read_claude, "Codex": _read_codex, "Grok": _read_grok,
    "Gemini": _read_gemini, "Copilot": _read_copilot}
# It has a droid too, but it is a mix of them, so it has no limits of its own.
SPLICE = "Splice"
# These have a droid, and run through the OpenCode server, which has no limits to read.
SERVERS = ("Qwen", "DeepSeek")
DROIDS = frozenset({*READERS, SPLICE, *SERVERS})
