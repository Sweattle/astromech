"""Where the project is hosted: what Release needs from GitHub or Azure DevOps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class PullRequest:
    url: str
    open: bool
    commit: str  # the last commit on its branch, or nothing if the host hasn't said yet


class Host(Protocol):
    """One way to open a pull request. Nothing here can merge one."""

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
