"""Shared by the bounded team tests: a small repo, and a pretend Claude."""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# Python for the pretend tools. On Windows the one in a virtual environment starts
# a second Python, and they need nothing that is installed.
PYTHON = (getattr(sys, "_base_executable", sys.executable), "-I", "-S")

# Prints the next reply in its folder and keeps the prompt it was given.
_PRETEND_CLAUDE = """
import json, pathlib, sys, time
folder = pathlib.Path(sys.argv[1])
if "auth" in sys.argv:
    print('{"loggedIn": true}')
    sys.exit()
number = len(list(folder.glob("prompt-*")))
(folder / f"prompt-{number}").write_bytes(sys.stdin.buffer.read())
(folder / "arguments").write_text("\\n".join(sys.argv[2:]), encoding="utf-8")
reply = folder / f"reply-{number}"
if not reply.exists():
    sys.exit("no reply left")
text = reply.read_text(encoding="utf-8")
if text == "hang":
    time.sleep(60)
if text.startswith("touch "):
    pathlib.Path("touched.txt").write_text("x")
    text = text[6:]
changes = folder / f"changes-{number}"
# The real one refuses every edit unless it is told to accept them.
forced = (folder / f"forced-{number}").exists()
if changes.exists() and (forced or "acceptEdits" in sys.argv):
    for name, content in json.loads(changes.read_text(encoding="utf-8")).items():
        path = pathlib.Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
print(text)
"""


def git(folder: Path, *command: str) -> str:
    done = subprocess.run(["git", *command], cwd=folder, check=True,
                          capture_output=True, text=True)
    return done.stdout.strip()


def commit(folder: Path, message: str) -> None:
    git(folder, "-c", "user.name=T", "-c", "user.email=t@example.com",
        "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)


@functools.cache
def _template() -> tempfile.TemporaryDirectory[str]:
    """The small repo and a clone of it, made once and then copied for each test:
    starting Git takes far longer than copying a few small files."""
    made = tempfile.TemporaryDirectory()
    folder = Path(made.name)
    original = folder / "original"
    (original / "src").mkdir(parents=True)
    (original / "src" / "cli.py").write_text("x = 1\n", encoding="utf-8")
    git(original, "init", "-q", "-b", "main")
    git(original, "add", ".")
    commit(original, "first")
    git(folder, "clone", "-q", str(original), "work")
    copy = folder / "work"
    git(copy, "config", "user.name", "Someone")
    git(copy, "config", "user.email", "someone@example.com")
    git(copy, "config", "remote.origin.url", "ORIGINAL")
    return made


def make_work_copy(folder: Path) -> Path:
    """A clean copy of a small repo, with a job file beside it."""
    shutil.copytree(_template().name, folder, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("*.sample"))
    copy = folder / "work"
    config = copy / ".git" / "config"
    before, after = config.read_text(encoding="utf-8").split("ORIGINAL")
    original = str(folder / "original").replace("\\", "\\\\")
    config.write_text(f'{before}"{original}"{after}', encoding="utf-8")
    (folder / "job.txt").write_text("Fix the bug.\nLeave the rest alone.\n",
                                    encoding="utf-8")
    return copy


class PretendClaude:
    """A command that stands in for `claude`, giving replies you line up."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder / "pretend-claude"
        self._folder.mkdir()
        script = self._folder / "claude.py"
        script.write_text(_PRETEND_CLAUDE, encoding="utf-8")
        self.command = (*PYTHON, str(script), str(self._folder))
        self._lined_up = 0

    def reply(self, text: str) -> None:
        """Line up exactly this output for the next call."""
        path = self._folder / f"reply-{self._lined_up}"
        path.write_text(text, encoding="utf-8")
        self._lined_up += 1

    def answer(self, answer: Any, *, first: str = "",
               model: str = "claude-opus-5-6",
               changes: dict[str, str] | None = None, forced: bool = False,
               usage: dict[str, int] | None = None) -> None:
        """Line up a normal, finished call in which `model` gives this answer.

        `changes` are files it writes first: a path and what to put in it. They
        need permission to save edits, unless `forced`: a change that got in anyway.
        `usage` is the token counts it reports at the end; without it, none.
        """
        if changes:
            (self._folder / f"changes-{self._lined_up}").write_text(
                json.dumps(changes), encoding="utf-8")
        if forced:
            (self._folder / f"forced-{self._lined_up}").touch()
        says = json.dumps({"type": "assistant", "message": {"model": model, "content": []}})
        self.reply(first + says + "\n" + json.dumps({
            "type": "result", "subtype": "success", "is_error": False,
            "duration_ms": 2000, "total_cost_usd": 0.05, "structured_output": answer,
            **({} if usage is None else {"usage": usage})}))

    def fail(self, subtype: str, result: str | None = None,
             usage: dict[str, int] | None = None) -> None:
        """Line up a call that ends in an error."""
        self.reply(json.dumps({
            "type": "result", "subtype": subtype, "is_error": True, "result": result,
            **({} if usage is None else {"usage": usage})}))

    @property
    def prompts(self) -> list[str]:
        """What it was asked, oldest first."""
        found = sorted(self._folder.glob("prompt-*"))
        return [path.read_text(encoding="utf-8") for path in found]

    @property
    def arguments(self) -> list[str]:
        """The options of its latest call."""
        return (self._folder / "arguments").read_text(encoding="utf-8").splitlines()
