"""The file tools of an agent that Astromech runs itself, and what keeps them in its folder.

The agent only asks. Every read and every change is made here, so nothing it writes can
reach outside the work copy or into Git's own files, whatever its model or its endpoint
does. There is no tool for running a command or going online, so it can't.
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .candidate import all_files

_MOST_LINES = 600  # of a file, in one read
_MOST_LETTERS = 40_000  # in any one answer
_MOST_FILES = 400
_MOST_FOUND = 100
_BIGGEST = 2_000_000  # bytes of a file that is worth opening


class ToolError(Exception):
    """What the agent asked for can't be done. It is told why, and can try again."""


@dataclass(frozen=True)
class _Tool:
    says: str
    does: Callable[[Files, Mapping[str, Any]], str]
    needs: Mapping[str, str]  # what has to be given, and what each is. All of them are text
    may: Mapping[str, str]  # whole numbers and text that can be left out
    changes: bool = False


class Files:
    """The tools one agent has, in one folder. `allowed` is what its role may do."""

    def __init__(self, folder: Path, allowed: Sequence[str]) -> None:
        self._top = folder.resolve()
        self._tools = {name: _TOOLS[name] for one in allowed for name in (_NAMES.get(one),) if name}

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def changes(self, name: str) -> bool:
        return name in self._tools and self._tools[name].changes

    def described(self) -> list[dict[str, Any]]:
        """The tools, as an endpoint is told about them."""
        return [function(name, tool.says, {
            "type": "object", "additionalProperties": False, "required": list(tool.needs),
            "properties": {**{one: {"type": "string", "description": what}
                              for one, what in tool.needs.items()},
                           **{one: {"type": "integer" if one in _NUMBERS else "string",
                                    "description": what} for one, what in tool.may.items()}},
        }) for name, tool in self._tools.items()]

    def use(self, name: str, given: str) -> str:
        """Do what was asked, and say what came of it.

        Raises:
            ToolError: It can't be done, or it isn't one of this agent's tools.
        """
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"there is no tool called {name}. You have {', '.join(self._tools)}")
        try:
            asked = json.loads(given or "{}")
        except ValueError as error:
            raise ToolError(f"that isn't JSON: {error}. If it was cut short, do it in smaller "
                            "parts") from error
        if not isinstance(asked, dict):
            raise ToolError("give an object with a value for each name")
        for one in tool.needs:
            if not isinstance(asked.get(one), str):
                raise ToolError(f"{one} is missing, or isn't text")
        try:
            said = tool.does(self, asked)
        except OSError as error:
            raise ToolError(error.strerror or str(error)) from error
        return said if len(said) <= _MOST_LETTERS else f"{said[:_MOST_LETTERS]}\n[cut short here]"

    # -- where a path really leads ------------------------------------------- #

    def _find(self, given: str) -> Path:
        """The file a path names, if it is one the agent may touch.

        One file can have several names. Windows opens `.git/config` for `.git./config` and
        `GIT~1/config` too, and a link can lead anywhere, so this looks at where the path
        really goes as well as at how it is written.
        """
        text = given.strip().replace("\\", "/")
        if not text or "\0" in text:
            raise ToolError("give the path of a file")
        if PurePosixPath(text).is_absolute() or PureWindowsPath(text).drive:
            real = Path(text).resolve()  # models like whole paths: fine, if it is in here
            if not real.is_relative_to(self._top):
                raise ToolError(f"{given} is outside your folder")
            text = real.relative_to(self._top).as_posix()
        parts = PurePosixPath(text).parts
        if ".." in parts or ":" in text:
            raise ToolError(f"{given} is outside your folder")
        if any(part.endswith((".", " ")) for part in parts):
            raise ToolError(f"{given} has a name that ends in a dot or a space")
        if rest := self._without_top(parts):
            raise ToolError(f"paths start from the top of your folder, so that is {rest}")
        real = (self._top / text).resolve()
        if not real.is_relative_to(self._top):
            raise ToolError(f"{given} is outside your folder")
        if any(_is_gits(part) for part in (*parts, *real.relative_to(self._top).parts)):
            raise ToolError(f"{given} belongs to Git, so leave it alone")
        return real

    def _without_top(self, parts: Sequence[str]) -> str:
        """What is left of a path that begins with the way to this folder, as when a model
        drops the start of a whole path. It would make a copy of those folders in here."""
        top = [part.lower() for part in self._top.parts]
        for many in range(min(len(parts) - 1, len(top)), 1, -1):
            if ([part.lower() for part in parts[:many]] == top[-many:]
                    and not (self._top / parts[0]).exists()):
                return "/".join(parts[many:])
        return ""

    def _text(self, given: str) -> tuple[Path, str]:
        """A file and what is in it."""
        path = self._find(given)
        if not path.is_file():
            raise ToolError(f"there is no file {given}")
        if path.stat().st_size > _BIGGEST:
            raise ToolError(f"{given} is too big to open")
        try:
            return path, path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"{given} isn't text") from None

    def _listed(self, asked: Mapping[str, Any]) -> list[str]:
        """The project's files that fit `files`, or all of them. Those Git ignores are left out."""
        wanted = str(asked.get("files") or "*").replace("\\", "/")
        return [name for name in all_files(self._top) if fnmatch.fnmatch(name, wanted)
                or fnmatch.fnmatch(PurePosixPath(name).name, wanted)]

    # -- the tools ----------------------------------------------------------- #

    def _read(self, asked: Mapping[str, Any]) -> str:
        _, text = self._text(asked["path"])
        lines = text.splitlines()
        first = max(_number(asked, "first", 1), 1)
        most = min(max(_number(asked, "lines", _MOST_LINES), 1), _MOST_LINES)
        shown = lines[first - 1:first - 1 + most]
        if not shown:
            return "[the file is empty]" if not lines else f"[it only has {len(lines)} lines]"
        after = first - 1 + len(shown)
        more = f"\n[{len(lines) - after} more lines: go on from {after + 1}]" if after < len(lines) else ""
        return "\n".join(f"{number}\t{line}" for number, line in enumerate(shown, first)) + more

    def _list(self, asked: Mapping[str, Any]) -> str:
        names = self._listed(asked)
        more = f"\n[and {len(names) - _MOST_FILES} more]" if len(names) > _MOST_FILES else ""
        return "\n".join(names[:_MOST_FILES]) + more if names else "[no file fits that]"

    def _search(self, asked: Mapping[str, Any]) -> str:
        # Plain text, not a pattern: some patterns take for ever, and nothing could stop one.
        wanted = asked["text"].lower()
        if not wanted.strip():
            raise ToolError("give some text to look for")
        found: list[str] = []
        for name in self._listed(asked):
            try:
                _, text = self._text(name)
            except (ToolError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if wanted in line.lower():
                    found.append(f"{name}:{number}: {line.strip()[:300]}")
                    if len(found) == _MOST_FOUND:
                        return "\n".join([*found, "[there may be more: say which files]"])
        return "\n".join(found) or "[nothing has that in it]"

    def _edit(self, asked: Mapping[str, Any]) -> str:
        path, text = self._text(asked["path"])
        # A model writes \n, whatever the file has. The file keeps its own.
        windows = "\r\n" in text
        plain, old, new = (one.replace("\r\n", "\n") for one in (text, asked["old"], asked["new"]))
        if not old:
            raise ToolError("old is empty. To make a new file, write it")
        if (times := plain.count(old)) != 1:
            raise ToolError(f"old is in the file {times} times, and has to be there once. "
                            + ("Read it again, and leave out the line numbers" if not times
                               else "Give more of the lines around it"))
        _save(path, plain.replace(old, new), windows)
        return "Done."

    def _write(self, asked: Mapping[str, Any]) -> str:
        path = self._find(asked["path"])
        if path == self._top or path.is_dir():
            raise ToolError(f"{asked['path']} is a folder")
        windows = path.is_file() and b"\r\n" in path.read_bytes()
        path.parent.mkdir(parents=True, exist_ok=True)
        _save(path, asked["text"].replace("\r\n", "\n"), windows)
        return "Done."


def function(name: str, says: str, parameters: Mapping[str, Any]) -> dict[str, Any]:
    """A tool, in the words of the chat completions API."""
    return {"type": "function",
            "function": {"name": name, "description": says, "parameters": parameters}}


def _is_gits(part: str) -> bool:
    return part.lower() == ".git" or part.lower().startswith("git~")


def _number(asked: Mapping[str, Any], name: str, usual: int) -> int:
    given = asked.get(name)
    if given is None:
        return usual
    try:
        return int(given)
    except (TypeError, ValueError):
        raise ToolError(f"{name} isn't a whole number") from None


def _save(path: Path, text: str, windows: bool) -> None:
    path.write_bytes((text.replace("\n", "\r\n") if windows else text).encode("utf-8"))


_PATH = "The file, from the top of your folder"
_WHICH = "Only these files, such as *.py or src/*"
_NUMBERS = ("first", "lines")
_TOOLS = {
    "read_file": _Tool(
        "Read a text file. Each line has its number in front, which isn't in the file.",
        Files._read, {"path": _PATH},
        {"first": "The line to start from", "lines": f"How many, up to {_MOST_LINES}"}),
    "search": _Tool(
        "Find the lines that have this text in them, in any case.", Files._search,
        {"text": "Plain text, not a pattern"}, {"files": _WHICH}),
    "list_files": _Tool("List the project's files.", Files._list, {}, {"files": _WHICH}),
    "edit_file": _Tool(
        "Change one place in a file.", Files._edit,
        {"path": _PATH, "old": "What is there now, exactly, without line numbers. It has to be "
                               "in the file only once", "new": "What to put there"}, {}, True),
    "write_file": _Tool(
        "Make a new file, or replace all of one.", Files._write,
        {"path": _PATH, "text": "Everything that will be in it"}, {}, True),
}
# What a role's tools are called here.
_NAMES = {"Read": "read_file", "Grep": "search", "Glob": "list_files", "Edit": "edit_file",
          "Write": "write_file"}
