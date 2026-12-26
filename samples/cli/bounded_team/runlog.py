"""The live log: one file per run, showing who said what as it happens.

    log = RunLog(Path("state/build-1.log"))
    log.write(Speaker.CODER, "EDIT: src/astromech/cli.py")
    log.write(Speaker.ENFORCER, "REJECT: not in the contract", Level.ERROR)

The lines are in the layout CMTrace reads, so CMTrace can open the file.

This log is for watching a run. It is not the record of what happened: that is
Astromech's audit trail. So a log line that can't be written never stops a run.
"""

from __future__ import annotations

import logging
from datetime import datetime
from enum import Enum, IntEnum
from pathlib import Path
from threading import Lock

_warnings = logging.getLogger(__name__)


class Speaker(Enum):
    """Everyone who can write to the log. The value is the name shown."""

    ASTROMECH = "Astromech"
    PLANNER = "Planner"
    IMPLEMENTATION_LENS = "Implementation Reviewer"
    TEST_STRATEGY_LENS = "Test Strategy Reviewer"
    RISK_LENS = "Risk Reviewer"
    CODER = "Coder"
    ENFORCER = "Enforcer"
    CODE_REVIEWER = "Code Reviewer"
    RELEASE_MANAGER = "Release Manager"


class Level(IntEnum):
    """How serious a line is. The numbers are CMTrace's, and decide the colour."""

    INFO = 1
    WARNING = 2
    ERROR = 3


def format_line(speaker: Speaker, message: str, level: Level, when: datetime) -> str:
    """Return one log line in CMTrace's layout. `when` must have a time zone."""
    offset = when.utcoffset()
    if offset is None:
        raise ValueError("when must have a time zone")

    # CMTrace wants the gap to UTC in minutes, with the sign turned round:
    # Pacific winter time is UTC-8, so it is written +480.
    minutes = -int(offset.total_seconds() // 60)
    clock = f"{when:%H:%M:%S}.{when.microsecond // 1000:03d}"

    return (
        f"<![LOG[{_make_safe(message)}]LOG]!>"
        f'<time="{clock}{minutes:+d}" date="{when:%m-%d-%Y}" '
        f'component="{speaker.value}" context="" type="{level.value}" '
        f'thread="1" file="">'
    )


def _make_safe(message: str) -> str:
    """Stop text written by an AI from breaking the layout.

    "]LOG]!>" ends a message. If an agent wrote it, the rest of its text could
    pass for a line from someone else, so a space is put in the middle.
    Characters that can't be shown, such as colour codes, become spaces.
    """
    shown = "".join(c if c.isprintable() else " " for c in message)
    return shown.replace("]LOG]!>", "]LOG] !>")


class RunLog:
    """Adds lines to one run's log file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = Lock()

    def write(self, speaker: Speaker, message: str, level: Level = Level.INFO) -> None:
        """Add a message. Each line of a longer message gets its own log line."""
        now = datetime.now().astimezone()  # this computer's local time zone
        lines = [
            format_line(speaker, text, level, now) + "\n"
            for text in message.splitlines()
            if text.strip()  # leave out blank lines
        ]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Open and close the file every time, so a viewer sees each line at once.
            with self._lock, self.path.open(
                "a", encoding="utf-8", errors="replace", newline="\n",
            ) as file:
                file.writelines(lines)
        except OSError as error:
            _warnings.warning("could not write to the log %s: %s", self.path, error)
