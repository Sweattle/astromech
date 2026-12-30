"""Each runbook set's newest job: the trip its runs are recorded under, and the runs
from before it, so that they don't come back when the panel is opened again."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..groups import replace_file


class Jobs:
    """Without a path nothing is kept."""

    def __init__(self, path: Path | None) -> None:
        self._path = path

    def of(self, set_file: Path) -> tuple[str, dict[str, str]]:
        """The job's id and, by runbook name, the runs that aren't part of it. A file
        that can't be read counts as no job."""
        kept: Any = self._read().get(str(set_file))
        try:
            return str(kept["job"]), {str(name): str(run) for name, run in kept["away"].items()}
        except (TypeError, KeyError, AttributeError):
            return "", {}

    def keep(self, set_file: Path, job: str, away: dict[str, str]) -> None:
        if self._path is not None:
            kept = {**self._read(), str(set_file): {"job": job, "away": away}}
            replace_file(self._path, json.dumps(kept, indent=2) + "\n")

    def _read(self) -> dict[str, Any]:
        if self._path is None:
            return {}
        try:
            kept = json.loads(self._path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            return {}
        return kept if isinstance(kept, dict) else {}
