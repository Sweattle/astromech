"""Puts what an agent does into the live log, as it does it.

`claude -p --output-format stream-json --verbose` prints one line of JSON for
each thing an agent does, and Grok can print the same. Give each line to
`AgentLog.add` as it arrives, and the log shows:

    SAYS: I am going to change the starting value, because...
    EDIT: biggest.py
      - best = 0
      + best = xs[0]

or, for an agent that only reads:

    CHECKING: an empty list gives nothing back

The log is for the owner, so it shows what an agent changes and why, and what goes
wrong. Reading and searching are left out, and so is what it says about them.

An agent's private thinking is never sent to us, only what it says out loud.
So `EXPLAIN` goes in the prompt of an agent that makes changes, to make it say why,
and `KEEP_POSTED` in the prompt of one that only reads, so it isn't silent for minutes.
"""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path
from typing import Any

from .runlog import Level, RunLog, Speaker

EXPLAIN = (
    "Before each change to a file, say in one plain sentence what you are about to "
    "change and why. Say nothing about reading or searching."
)
KEEP_POSTED = (
    "The owner is watching you work. Each time you move on to something else, and once "
    "more before you answer, first write one short line that starts with CHECKING: and "
    "says in plain words what you are about to check, such as \"CHECKING: an empty list "
    "gives nothing back\". Say what the software should do. Never name a file, a search "
    "or a tool."
)
_CHECKING = re.compile(r"^[ *_]*CHECKING:[ *_]*(\S.*?)[ *_.\r]*$", re.MULTILINE)

# The actions worth showing: the ones that change a file. Grok has its own names for them.
_CHANGES = {"Edit": "EDIT", "Write": "WRITE", "search_replace": "EDIT", "write": "WRITE"}


class AgentLog:
    """Turns one agent's output into lines in the run's log."""

    def __init__(self, log: RunLog, speaker: Speaker, folder: Path) -> None:
        self._log = log
        self._speaker = speaker
        self._folder = folder  # where the agent works; file names are shown from here
        self._said = ""  # shown only if a change comes next

    def add(self, line: str) -> None:
        """Log one line of the agent's output. Lines with nothing to show are skipped."""
        if not line.strip():
            return
        try:
            self._add_event(json.loads(line))
        except (ValueError, TypeError, KeyError, AttributeError):
            # The log is only for watching, so output we can't read never stops a run.
            self._log.write(
                Speaker.ASTROMECH,
                f"Could not read a line of output from the {self._speaker.value}",
                Level.WARNING,
            )

    def _add_event(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        if kind == "assistant":
            for block in event["message"]["content"]:
                if block["type"] == "text":
                    self._said = block["text"].strip()
                    for what in checking(self._said):
                        self._write(f"CHECKING: {what}")
                elif block["type"] == "tool_use":
                    if block["name"] in _CHANGES:
                        self._add_change(_CHANGES[block["name"]], block["input"])
                    self._said = ""
        elif kind == "user":
            # What came back from an action. Only a failure is worth a line.
            for block in event["message"]["content"]:
                if isinstance(block, dict) and block.get("is_error"):
                    self._write(f"FAILED: {block.get('content')}", Level.WARNING)
        elif kind == "result" and event.get("is_error"):
            reason = event.get("result") or event.get("errors") or event.get("subtype")
            self._write(f"STOPPED: {reason}", Level.ERROR)

    def _add_change(self, what: str, details: dict[str, Any]) -> None:
        if self._said:
            self._write(f"SAYS: {self._said}")
        self._write(f"{what}: {self._short_name(details['file_path'])}")
        if what == "EDIT":
            self._write(_changes(details["old_string"], details["new_string"]))
        else:
            self._write(_changes("", details["content"]))

    def _short_name(self, file_path: str) -> str:
        """The file's path inside the agent's folder, or all of it if it's elsewhere."""
        try:
            return Path(file_path).relative_to(self._folder).as_posix()
        except ValueError:
            return file_path

    def _write(self, message: str, level: Level = Level.INFO) -> None:
        self._log.write(self._speaker, message, level)


def checking(said: str) -> list[str]:
    """What an agent that only reads says it is about to check."""
    return _CHECKING.findall(said)


def _changes(old: str, new: str) -> str:
    """The lines taken out (-) and put in (+), without the ones that stayed the same."""
    diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), n=0, lineterm=""))
    # The first two lines are headings, and "@@" lines are positions.
    return "\n".join(f"  {line[0]} {line[1:]}" for line in diff[2:] if line[0] != "@")
