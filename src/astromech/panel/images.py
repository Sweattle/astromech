"""The variable groups' images: Astromech's own copies, beside the groups file.

A copy's file is called after its group's ID, then something random and its type,
so a new image never writes over the old one.
"""

from __future__ import annotations

import base64
import os
import secrets
from contextlib import suppress
from pathlib import Path

from .groups import GroupError

_FOLDER = "variable-group-images"
_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}


def _kind(data: bytes) -> str | None:
    """The file type its first bytes say it is, if it is one that works."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def decode(text: str) -> bytes:
    """The image the page sent, as long as it is one that works."""
    try:
        data = base64.b64decode(text, validate=True)
    except ValueError as error:
        raise GroupError("That image can't be read.") from error
    if _kind(data) is None:
        raise GroupError("Only PNG, JPEG and WebP images work.")
    return data


def _path(groups_file: Path, number: int, image: str) -> Path:
    return groups_file.parent / _FOLDER / f"{number}-{image}"


def write(groups_file: Path, number: int, data: bytes) -> str:
    """Keep a copy for the group with this ID. Returns what to record for it."""
    image = f"{secrets.token_hex(8)}.{_kind(data)}"
    path = _path(groups_file, number, image)
    new = path.with_name(f"{path.name}.new")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new.write_bytes(data)
        os.replace(new, path)
    except OSError as error:
        with suppress(OSError):
            new.unlink(missing_ok=True)
        raise GroupError(f"The image can't be saved: {error}") from error
    return image


def read(groups_file: Path, number: int, image: str) -> tuple[str, bytes] | None:
    """The copy's type and bytes, or None if there is none that works."""
    if not image:
        return None
    try:
        data = _path(groups_file, number, image).read_bytes()
    except OSError:
        return None
    kind = _kind(data)
    return None if kind is None else (_TYPES[kind], data)


def remove(groups_file: Path, number: int, keep: str = "") -> None:
    """Delete this group's copies, apart from `keep`. One that won't go is left."""
    with suppress(OSError):
        for path in (groups_file.parent / _FOLDER).glob(f"{number}-*"):
            if path.name != f"{number}-{keep}":
                with suppress(OSError):
                    path.unlink()
