"""Puts what an agent does into the live log, for an AI that doesn't say what it changed.
Git shows the change instead. The log looks as it does in agentlog.py.
"""

from __future__ import annotations

import re
from pathlib import Path

from astromech.operations import PreIssuanceFailure

from .agentlog import checking
from .candidate import difference, tree_id
from .runlog import Level, RunLog, Speaker


class WorkLog:
    """Turns what one agent says and changes into lines in the run's log."""

    def __init__(self, log: RunLog, speaker: Speaker, folder: Path, edits: bool) -> None:
        self._log = log
        self._speaker = speaker
        self._folder = folder
        self._tree = tree_id(folder) if edits else None  # the code as last logged
        self._said = ""

    def says(self, text: str) -> None:
        """Something it said out loud."""
        self._said = text.strip()
        for what in checking(self._said):
            self.write(f"CHECKING: {what}")

    def show_changes(self) -> None:
        """What is different in the work copy since the last look."""
        if self._tree is None:
            return
        try:
            now = tree_id(self._folder)
            change = difference(self._folder, self._tree, now) if now != self._tree else ""
        except PreIssuanceFailure:
            return  # only for watching: the run looks at the code itself afterwards
        self._tree = now
        if change and self._said:
            self.write(f"SAYS: {self._said}")
            self._said = ""  # it can make several changes for the one reason
        for part in re.split(r"^diff --git .*\n", change, flags=re.MULTILINE)[1:]:
            self.write(_one_file(part))

    def unreadable(self) -> None:
        self._log.write(Speaker.ASTROMECH, "Could not read a line of output from the "
                                           f"{self._speaker.value}", Level.WARNING)

    def write(self, message: str, level: Level = Level.INFO) -> None:
        self._log.write(self._speaker, message, level)


def _one_file(change: str) -> str:
    """One file's part of a Git difference, as the log shows it."""
    head, _, body = change.partition("\n@@")
    names = dict(re.findall(r"^(---|\+\+\+) (.*?)\t?$", head, flags=re.MULTILINE))
    old, new = names.get("---", "/dev/null"), names.get("+++", "/dev/null")
    what = "WRITE" if old == "/dev/null" else "DELETE" if new == "/dev/null" else "EDIT"
    name = (old if what == "DELETE" else new).strip('"')[2:]
    lines = [f"  {line[0]} {line[1:]}" for line in body.splitlines()[1:]
             if line[:1] in ("+", "-")]
    return "\n".join([f"{what}: {name}", *lines])
