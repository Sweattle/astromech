"""The candidate: the code in the work copy, exactly as it is now.

Git can give a whole folder one fingerprint, called a tree id. Change any file
and the id changes. Every verdict is stored with the id of the code it was
about, so a verdict never carries over to different code.

Git normally builds that id from its staging area. These functions use a
staging area of their own, so the work copy's is left alone.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from astromech.operations import PreIssuanceFailure

from .agent import clean_environment


def tree_id(work: Path) -> str:
    """The fingerprint of the code as it is now, new and deleted files included."""
    with _own_index(work, "HEAD") as env:
        _git(work, "add", "--all", env=env)
        return _text(_git(work, "write-tree", env=env))


def tree_of(work: Path, commit: str) -> str:
    """The fingerprint of the code in a commit."""
    return _text(_git(work, "rev-parse", "--verify", f"{commit}^{{tree}}"))


def changed_files(work: Path, old: str, new: str) -> list[str]:
    """Every file that differs. A renamed file counts under both names."""
    return _names(_git(work, "diff-tree", "-r", "-z", "--no-renames", "--name-only", old, new))


def ignored_files(work: Path) -> list[str]:
    """Files Git ignores. They are not part of the fingerprint, so there must be none."""
    return _names(_git(work, "ls-files", "-z", "--others", "--ignored", "--exclude-standard"))


def difference(work: Path, old: str, new: str) -> str:
    """The change, as the lines taken out and put in."""
    return _git(work, "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                "--no-renames", old, new).decode("utf-8", "replace")


def line_count(work: Path, tree: str, path: str) -> int | None:
    """How many lines a file has in that tree, or None if it isn't in it."""
    if path not in _names(_git(work, "ls-tree", "-r", "-z", "--name-only", tree)):
        return None
    return len(_git(work, "cat-file", "blob", f"{tree}:{path}").splitlines())


def git_settings(work: Path) -> str:
    """A fingerprint of the files that decide what Git runs and where it pushes."""
    seen = hashlib.sha256()
    top = work / ".git"
    for path in sorted([top / "config", *top.glob("hooks/**/*"), *top.glob("info/**/*")]):
        if path.is_file():
            seen.update(f"{path.relative_to(top).as_posix()}\0".encode())
            seen.update(hashlib.sha256(path.read_bytes()).digest())
    return seen.hexdigest()


def make_commit(work: Path, tree: str, parent: str, message: str) -> str:
    """Make a commit holding exactly this code. No branch or file is touched."""
    return _text(_git(work, "commit-tree", tree, "-p", parent, "-m", message))


def push(work: Path, commit: str, branch: str) -> None:
    """Send the commit to a new branch. Never forced, so it can't replace anything."""
    _git(work, "push", "--quiet", "origin", f"{commit}:refs/heads/{branch}")


def put_back(work: Path, paths: Iterable[str], tree: str) -> None:
    """Make these files what they were in `tree`. Files it doesn't have are deleted.

    Only for files an agent or a test run made or changed: the start stage has
    already refused a work copy that held anything else.
    """
    with _own_index(work, tree) as env:
        known = set(_names(_git(work, "ls-files", "-z", env=env)))
        for path in paths:
            (work / path).unlink(missing_ok=True)
            if path in known:
                _git(work, "checkout-index", "--force", "--", path, env=env)


@contextmanager
def _own_index(work: Path, tree: str) -> Iterator[dict[str, str]]:
    """Settings that give Git a staging area of our own, filled from `tree`."""
    with tempfile.TemporaryDirectory() as folder:
        env = {**clean_environment(), "GIT_INDEX_FILE": os.path.join(folder, "index")}
        _git(work, "read-tree", tree, env=env)
        yield env


def _git(work: Path, *command: str, env: Mapping[str, str] | None = None) -> bytes:
    """What Git printed. If Git fails we know nothing, so the run stops."""
    try:
        done = subprocess.run(
            ["git", *command], cwd=work, env=env or clean_environment(),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PreIssuanceFailure(f"could not run git {command[0]}: {error}") from error
    if done.returncode:
        raise PreIssuanceFailure(f"git {command[0]} failed: {_text(done.stderr)}")
    return done.stdout


def _text(data: bytes) -> str:
    return data.decode("utf-8", "replace").strip()


def _names(data: bytes) -> list[str]:
    return [name for name in data.decode("utf-8", "surrogateescape").split("\0") if name]
