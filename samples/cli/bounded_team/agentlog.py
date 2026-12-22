"""Puts what an agent does into the live log, as it does it.

`claude -p --output-format stream-json --verbose` prints one line of JSON for
each thing an agent does. Give each line to `AgentLog.add` as it arrives, and
the log shows:

    SAYS: I am going to change the starting value, because...
    EDIT: biggest.py
      - best = 0
      + best = xs[0]

An agent's private thinking is never sent to us, only what it says out loud.
So `EXPLAIN` goes in every agent's prompt, to make it say why.
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path
from typing import Any

from .runlog import Level, RunLog, Speaker

EXPLAIN = (
    "Before each action, say in one plain sentence what you are about to do and why. "
    "When you have finished, say what you did."
)

# How an agent hands in its answer. It isn't work, so it isn't logged here:
# the stage that asked for the answer reads it and logs the verdict.
_ANSWER_TOOL = "StructuredOutput"


class AgentLog:
    """Turns one agent's output into lines in the run's log."""

    def __init__(self, log: RunLog, speaker: Speaker, folder: Path) -> None:
        self._log = log
        self._speaker = speaker
        self._folder = folder  # where the agent works; file names are shown from here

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
                    self._write("SAYS: " + block["text"].strip())
                elif block["type"] == "tool_use" and block["name"] != _ANSWER_TOOL:
                    self._add_action(block["name"], block["input"])
        elif kind == "user":
            # What came back from an action. Only a failure is worth a line.
            for block in event["message"]["content"]:
                if isinstance(block, dict) and block.get("is_error"):
                    self._write(f"FAILED: {block.get('content')}", Level.WARNING)
        elif kind == "result" and event.get("is_error"):
            reason = event.get("result") or event.get("errors") or event.get("subtype")
            self._write(f"STOPPED: {reason}", Level.ERROR)

    def _add_action(self, tool: str, details: dict[str, Any]) -> None:
        # Edit and Read name a file; Grep and Glob have a pattern to look for.
        target = details.get("pattern") or self._short_name(details.get("file_path", ""))
        self._write(f"{tool.upper()}: {target}")
        if tool == "Edit":
            self._write(_changes(details["old_string"], details["new_string"]))
        elif tool == "Write":
            self._write(_changes("", details["content"]))

    def _short_name(self, file_path: str) -> str:
        """The file's path inside the agent's folder, or all of it if it's elsewhere."""
        try:
            return Path(file_path).relative_to(self._folder).as_posix()
        except ValueError:
            return file_path

    def _write(self, message: str, level: Level = Level.INFO) -> None:
        self._log.write(self._speaker, message, level)


def _changes(old: str, new: str) -> str:
    """The lines taken out (-) and put in (+), without the ones that stayed the same."""
    diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), n=0, lineterm=""))
    # The first two lines are headings, and "@@" lines are positions.
    return "\n".join(f"  {line[0]} {line[1:]}" for line in diff[2:] if line[0] != "@")
