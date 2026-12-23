"""Reads a live log: which file to watch, and what is new in it."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# CMTrace's layout, one entry per line:
# <![LOG[message]LOG]!><time="10:15:32.007+480" date="12-22-2026" component="Coder" ...>
_LINE = re.compile(
    r'<!\[LOG\[(?P<text>.*?)\]LOG\]!>'
    r'<time="(?P<time>[\d:.]+)[^"]*" date="(?P<date>[^"]*)" component="(?P<who>[^"]*)" '
    r'context="[^"]*" type="(?P<level>[123])" thread="[^"]*" file="[^"]*">'
)


@dataclass(frozen=True)
class LogLine:
    """One line of the log. `level` is 1 for information, 2 a warning, 3 an error."""

    who: str
    text: str
    level: int
    time: str
    date: str


@dataclass(frozen=True)
class News:
    """What was added to the log since the last look."""

    lines: list[LogLine]
    position: int  # where to start next time, in bytes
    restarted: bool  # the file is shorter than before, so this is all of it again


def find_log(path: Path) -> Path:
    """The log to watch: `path` itself or, if it is a folder, the newest log in it."""
    if not path.is_dir():
        return path
    logs = [file for file in path.glob("*.log") if file.is_file()]
    if not logs:
        raise FileNotFoundError(f"there is no .log file in {path}")
    return max(logs, key=lambda file: file.stat().st_mtime)


def read_news(path: Path, position: int) -> News:
    """Everything added after `position`. A log that isn't there yet has no lines."""
    try:
        with path.open("rb") as file:
            size = file.seek(0, 2)  # 2 means "from the end"
            restarted = size < position
            start = 0 if restarted else position
            file.seek(start)
            added = file.read()
    except FileNotFoundError:
        return News([], 0, restarted=position > 0)

    # The last line may be only half written. Leave it for next time.
    whole = added[:added.rfind(b"\n") + 1]
    rows = whole.decode("utf-8", errors="replace").split("\n")
    return News([_parse(row) for row in rows if row.strip()], start + len(whole), restarted)


def _parse(row: str) -> LogLine:
    match = _LINE.fullmatch(row.rstrip("\r"))
    if match is None:
        # Show it rather than hide it, but don't guess who wrote it.
        return LogLine("Unknown", row.rstrip("\r"), 2, "", "")
    return LogLine(match["who"], match["text"], int(match["level"]), match["time"], match["date"])
