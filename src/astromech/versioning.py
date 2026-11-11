"""Runbook version pin: what code a run began with, so a resume can tell if it changed.

A run can stop for days at a gate. If the runbook's code is edited in between,
the next `run` would carry on with code nobody approved. So every run is pinned
to a fingerprint of its runbook when it is first opened, and the Runner refuses
to continue a run whose runbook no longer has that fingerprint.

The fingerprint is a SHA-256 over:

* the declaration: the runbook id and, for each stage in order, its id,
  reversibility, gate and the class of its handler;
* the source files: the module the `Runbook` was built in, the module of each
  handler's class, and every ``.py`` file in the package folder of each of those
  modules (subfolders too), so shared helpers count;
* anything else the author names with ``Runbook(..., sources=[...])``: a script,
  a template, a folder;
* the optional label ``Runbook(..., version="1.4.0")``.

Line endings are normalised before hashing, so a Windows checkout and a Linux
agent agree on the same commit.

What it does not cover: third-party packages, the standard library, Astromech
itself, and files a handler loads at run time that were not named in `sources`.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import sysconfig
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, ModuleType

Source = str | Path | ModuleType

DECLARATION = "(declaration)"
LABEL = "(label)"
_SHOWN = {DECLARATION: "the stage declaration", LABEL: "the version label"}

# Folders never walked when a package folder or a named folder is hashed.
_SKIP_DIRS = frozenset({"__pycache__", "node_modules", "site-packages", "dist-packages"})

# Per-file hashes are kept on the run record only to say *what* changed; they
# are shortened, and dropped altogether past this size (a table property holds
# 32K characters).
_MANIFEST_HASH_LEN = 16
_MANIFEST_MAX_CHARS = 24_000


@dataclass(frozen=True)
class RunbookVersion:
    """The fingerprint of a runbook, and what went into it."""

    fingerprint: str  # 64 hex characters
    label: str | None  # the author's own version label, if any
    sources: Mapping[str, str]  # name -> sha256 of the normalised content

    def __post_init__(self) -> None:
        object.__setattr__(self, "sources", MappingProxyType(dict(self.sources)))

    @property
    def short(self) -> str:
        """The first 12 characters, for messages."""
        return self.fingerprint[:12]

    def manifest(self) -> dict[str, str]:
        """Shortened per-source hashes to keep with the pin, or ``{}`` if there
        are too many to store. Only used to explain a change."""
        small = {name: digest[:_MANIFEST_HASH_LEN] for name, digest in self.sources.items()}
        if len(json.dumps(small, sort_keys=True)) > _MANIFEST_MAX_CHARS:
            return {}
        return small


def describe_version(fingerprint: str, label: str | None) -> str:
    """``1.4.0 (ab12cd34ef56)`` or just ``ab12cd34ef56``."""
    short = fingerprint[:12]
    return f"{label} ({short})" if label else short


def changed_sources(
    pinned: Mapping[str, str], current: RunbookVersion
) -> list[str]:
    """What differs between a pinned manifest and the runbook as it is now, as
    short phrases. Empty if the pinned manifest was not kept."""
    if not pinned:
        return []
    now = {name: digest[:_MANIFEST_HASH_LEN] for name, digest in current.sources.items()}
    out: list[str] = []
    for name in sorted(set(pinned) | set(now)):
        shown = _SHOWN.get(name, name)
        if name not in now:
            out.append(f"{shown} removed")
        elif name not in pinned:
            out.append(f"{shown} added")
        elif pinned[name] != now[name]:
            out.append(f"{shown} changed")
    return out


def describe_change(
    *,
    runbook_id: str,
    run_id: str,
    pinned_fingerprint: str,
    pinned_label: str | None,
    pinned_sources: Mapping[str, str],
    current: RunbookVersion,
) -> str:
    """The message for a run whose runbook is not the one it began with."""
    changes = changed_sources(pinned_sources, current)
    if len(changes) > 6:
        changes = [*changes[:6], f"and {len(changes) - 6} more"]
    what = f": {', '.join(changes)}" if changes else ""
    return (
        f"runbook {runbook_id!r} is not the code run {run_id} began with (began "
        f"with {describe_version(pinned_fingerprint, pinned_label)}, now "
        f"{describe_version(current.fingerprint, current.label)}{what}). Nothing "
        "was done. Put the old code back and run again, start a new run id, or "
        "have an approver accept the change: "
        f"astromech repin --run-id {run_id} --by <who> --reason <why>"
    )


# --------------------------------------------------------------------------- #
# Collecting what to hash
# --------------------------------------------------------------------------- #


def _normalise(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _digest(path: Path) -> str:
    return hashlib.sha256(_normalise(path.read_bytes())).hexdigest()


def file_digest(path: str | Path) -> str:
    """The SHA-256 a file is pinned under (line endings normalised)."""
    return _digest(Path(path))


def _is_stdlib(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if _SKIP_DIRS & set(resolved.parts):  # site-packages sits inside the stdlib folder
        return False
    paths = sysconfig.get_paths()
    for key in ("stdlib", "platstdlib"):
        root = paths.get(key)
        if root and resolved.is_relative_to(Path(root).resolve()):
            return True
    return False


def _walk(root: Path, *, suffix: str | None) -> list[Path]:
    found: list[Path] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for name in sorted(files):
            if suffix is None or name.endswith(suffix):
                found.append(Path(folder) / name)
    return found


def _module_files(module: ModuleType) -> dict[str, Path]:
    """The files that stand for `module`: itself, and its package folder."""
    file = getattr(module, "__file__", None)
    name = module.__name__
    if not file or name.split(".")[0] == "astromech":
        return {}
    path = Path(file)
    if _is_stdlib(path):
        return {}
    package = name if hasattr(module, "__path__") else name.rpartition(".")[0]
    if not package:  # a plain module on the path: just that file
        return {path.name: path}
    root = path.parent
    prefix = package.replace(".", "/")
    files = {
        f"{prefix}/{found.relative_to(root).as_posix()}": found
        for found in _walk(root, suffix=".py")
    }
    files.setdefault(f"{prefix}/{path.name}", path)  # a module with no .py source
    return files


def _named_files(source: str | Path) -> dict[str, Path]:
    path = Path(source)
    if path.is_dir():
        return {
            f"{path.name}/{found.relative_to(path).as_posix()}": found
            for found in _walk(path, suffix=None)
        }
    if not path.is_file():
        raise FileNotFoundError(f"pinned runbook source not found: {source}")
    return {path.name: path}


def runbook_version(
    *,
    runbook_id: str,
    label: str | None,
    declaration: Sequence[tuple[str, str, bool, str]],
    modules: Iterable[str],
    sources: Iterable[Source] = (),
) -> RunbookVersion:
    """Fingerprint a runbook.

    Args:
        runbook_id: The runbook's id.
        label: The author's version label, or None.
        declaration: Per stage, in order: id, reversibility, gated, handler class.
        modules: Names of the imported modules that define the runbook and its
            handlers. A name that is not imported is ignored.
        sources: Extra files, folders or modules the author wants pinned.

    Raises:
        FileNotFoundError: If a named source does not exist.
        ValueError: If two different files would be pinned under one name.
    """
    files: dict[str, Path] = {}

    def take(found: Mapping[str, Path]) -> None:
        for name, path in found.items():
            other = files.get(name)
            if other is not None and other.resolve() != path.resolve():
                raise ValueError(
                    f"two pinned runbook sources are both named {name!r}: "
                    f"{other} and {path}"
                )
            files[name] = path

    for module_name in sorted(set(modules)):
        module = sys.modules.get(module_name)
        if module is not None:
            take(_module_files(module))
    for source in sources:
        take(_module_files(source) if isinstance(source, ModuleType)
             else _named_files(source))

    declared = json.dumps(
        {"runbook_id": runbook_id, "stages": [list(row) for row in declaration]},
        sort_keys=True,
    )
    hashes = {name: _digest(path) for name, path in files.items()}
    hashes[DECLARATION] = hashlib.sha256(declared.encode("utf-8")).hexdigest()
    if label is not None:
        hashes[LABEL] = hashlib.sha256(label.encode("utf-8")).hexdigest()
    whole = json.dumps({"format": 1, "label": label, "sources": hashes}, sort_keys=True)
    return RunbookVersion(
        fingerprint=hashlib.sha256(whole.encode("utf-8")).hexdigest(),
        label=label,
        sources=hashes,
    )


__all__ = [
    "DECLARATION",
    "LABEL",
    "RunbookVersion",
    "Source",
    "changed_sources",
    "describe_change",
    "describe_version",
    "file_digest",
    "runbook_version",
]
