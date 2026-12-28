"""What this person has set for the AIs that have to be told where they are reached.

A `Choice` with a `connection` keeps what it was told here: a section of its own in one
file, which may hold passwords, so only its owner can read it (on Windows, whoever the folder
lets in). What is in a section is the connection's own business. The panel says where the file is, in the environment, so the runs
it starts and the checks it makes all read the same one.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .groups import replace_file

FILE_ENV = "ASTROMECH_DROID_CONNECTIONS"
_lock = threading.Lock()  # Windows can't replace a file while it is being read


class NotKept(Exception):
    """The file can't be read or written, or nobody said where it is."""


def kept(section: str) -> dict[str, Any]:
    """What was kept for this section. Nothing yet is an empty one."""
    with _lock:
        found = _read().get(section)
    return found if isinstance(found, dict) else {}


def keep(sections: Mapping[str, Mapping[str, Any]]) -> None:
    """Replace these sections, all at once, and leave the others."""
    path = _path()
    if path is None:
        raise NotKept(f"there is nowhere to keep this: open the panel, or set {FILE_ENV}")
    with _lock:
        text = json.dumps({**_read(), **sections}, indent=2) + "\n"
        try:
            replace_file(path, text, private=True)
        except OSError as error:
            raise NotKept(f"{path} can't be written: {error}") from error


def _path() -> Path | None:
    given = os.environ.get(FILE_ENV, "").strip()
    return Path(given) if given else None


def _read() -> dict[str, Any]:
    path = _path()
    if path is None:
        return {}
    try:
        found = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise NotKept(f"{path} can't be read: {error}. Put it right, or delete it and "
                      "connect again") from error
    if not isinstance(found, dict):
        raise NotKept(f"{path} doesn't make sense. Delete it and connect again")
    return found
