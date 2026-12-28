"""Where the project is hosted: what Release needs from GitHub or Azure DevOps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

CHANGED = "the pull request has changed since you read it. Look at it, and merge it there yourself"
CLOSED = "the pull request was closed without being merged"


@dataclass(frozen=True)
class PullRequest:
    url: str
    open: bool
    commit: str  # the last commit on its branch, or nothing if the host hasn't said yet


@dataclass(frozen=True)
class Standing:
    """Whether a pull request can be merged now."""

    merged: bool = False
    problem: str = ""  # what stops it, if anything does
    waiting: bool = False  # the problem may go away by itself
    checks: str = ""  # how its checks went


class Host(Protocol):
    """One way to open a pull request, and to merge it."""

    name: str
    sign_in: str  # the command that signs in
    longest: int | None  # how many characters a description may have

    def signed_in(self) -> bool: ...

    def find(self, branch: str) -> list[PullRequest]:
        """Every pull request ever made from this branch."""
        ...

    def create(self, *, branch: str, into: str, title: str, body: str) -> str:
        """Open one and return its address."""
        ...

    def standing(self, url: str, commit: str) -> Standing:
        """How the pull request that holds `commit` is doing. It only looks."""
        ...

    def others(self, into: str, url: str) -> list[str]:
        """The other open pull requests into this branch: each one's title and address."""
        ...

    def merge(self, url: str, commit: str) -> None:
        """Merge it, if `commit` is still the last one on its branch."""
        ...
