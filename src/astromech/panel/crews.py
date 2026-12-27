"""The models picked for each droid, kept for the next time the panel opens."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path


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
            kept = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(kept, dict):
            return {}
        return {droid: crew for droid, crew in kept.items() if isinstance(crew, str)}

    def keep(self, droid: str, crew: str) -> None:
        """An empty crew is the usual one, so there is nothing to keep."""
        if self._path is None:
            return
        with self._lock:
            kept = {**self.all(), droid: crew}
            text = json.dumps({one: held for one, held in kept.items() if held}, indent=2)
            self._path.parent.mkdir(parents=True, exist_ok=True)
            unfinished = self._path.with_name(self._path.name + ".tmp")
            unfinished.write_text(text + "\n", encoding="utf-8")
            os.replace(unfinished, self._path)
