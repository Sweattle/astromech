"""The models picked for each droid, kept for the next time the panel opens."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from ..groups import replace_file


class Crews:
    """A droid -> what its `crew` parameter would hold, in a file. Without a path nothing
    is kept."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._lock = threading.Lock()

    def all(self) -> dict[str, str]:
        """What was kept. A file that can't be read counts as empty: they are only picks."""
        if self._path is None:
            return {}
        try:
            with self._lock:  # Windows can't replace a file while it is being read
                return _read(self._path)
        except OSError:
            return {}

    def keep(self, droid: str, crew: str) -> None:
        """An empty crew is the usual one, so there is nothing to keep. It raises OSError if
        it can't be saved, or if what the others have can't be read just now."""
        if self._path is None:
            return
        with self._lock:
            kept = {**_read(self._path), droid: crew}
            text = json.dumps({one: held for one, held in kept.items() if held}, indent=2)
            replace_file(self._path, text + "\n")


def _read(path: Path) -> dict[str, str]:
    """What the file holds. If it makes no sense, that is nothing."""
    try:
        kept = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    if not isinstance(kept, dict):
        return {}
    return {droid: crew for droid, crew in kept.items() if isinstance(crew, str)}
