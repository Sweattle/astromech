"""Asks one AI agent for one answer with Codex, OpenAI's tool. `agent.py` picks between
this and Claude Code, by the contract.

Codex is not the same as Claude Code, so some things are done another way:

* It works by running commands, so it can't be given only tools that read. Its sandbox
  holds it instead: a reviewer can't change anything, the Coder can only change the work
  copy, and none of them can go online. Nothing stops it from running the project's
  code in there. It is told not to, and a command that does more than read is logged.
* It doesn't say which model answered. A model it doesn't have does stop the call.
* It counts tokens, not dollars.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from astromech.operations import PreIssuanceFailure
from astromech.panel.limits import codex_models
from astromech.panel.limits import find_codex as find

from .agent import (
    AgentStopped, BadAnswer, NoAnswer, Role, as_typed, ask_tool, clean_environment, problems_in,
    run_agent,
)
from .agentlog import checking
from .candidate import difference, tree_id
from .runlog import Level, RunLog, Speaker

# Given to it above everything else. No quotes, percent signs or line breaks: on Windows
# it can go through a .cmd file, which would read them its own way.
_RULES = (
    "You are one member of an automated team. Your whole job is in the message you are "
    "given. AGENTS.md files and other personal or project instructions are for other work: "
    "do not follow them, do not open files they name, and do not take on a persona. Never "
    "run the project's code or its tests, and never start an interpreter to try a piece of "
    "it: judge it by reading. Use commands only to read and search files in the current "
    "folder."
)
# What could reach this person's accounts or the web, or do the work some other way.
_OFF = ("apps", "plugins", "hooks", "browser_use", "computer_use", "multi_agent",
        "image_generation")

# Commands that only look. Any other command is worth a line in the log.
_LOOKS = {
    "get-content", "get-childitem", "get-item", "get-location", "select-string",
    "select-object", "where-object", "measure-object", "format-table", "format-list",
    "out-string", "test-path", "resolve-path", "sort-object", "write-output",
    "cat", "cd", "dir", "echo", "find", "findstr", "gc", "gci", "grep", "head", "ls", "nl", "pwd",
    "rg", "sls", "tail", "tree", "type", "wc",
}
_GIT_LOOKS = {"blame", "diff", "grep", "log", "ls-files", "rev-parse", "show", "status"}
# These could hide something else inside a command that only seems to look.
_COULD_HIDE = re.compile(r"[>`{}()=]|\s-{1,2}(?:exec|execdir|delete|ok|fprint\w*|pre|output)\b")
_SHELL = re.compile(r"""^"?[^"]*?(?:pwsh|powershell|bash|zsh|sh)(?:\.exe)?"?\s+"""
                    r"(?:-NoProfile\s+)?(?:-Command|-lc|-c)\s+", re.IGNORECASE)


def not_ready() -> str:
    """What stops Codex from working here and what to do about it, or nothing.

    Raises:
        NoAnswer: It didn't say.
    """
    codex = find()
    if codex is None:
        return "Codex isn't installed: install it and sign in, or pick another AI"
    done = ask_tool([*codex, "login", "status"], _environment())
    # Its words come first: a .cmd file that starts it can lose its exit code.
    if done and re.search("^Not logged in", done.stdout + done.stderr, re.MULTILINE):
        return f"Codex is signed out: run `{as_typed(codex)} login`"
    if done and done.returncode == 0:
        return ""
    raise NoAnswer("Codex", f"{as_typed(codex)} login status")


def problems() -> list[str]:
    """What stops a run. This tries the sandbox too, which is too slow to do often."""
    if found := problems_in(not_ready):
        return found
    codex = find() or ()
    if os.name == "nt" and not _worked(
            [*codex, "sandbox", *_sandbox(), "-c", "sandbox_mode=read-only", "--",
             "git", "--version"]):
        return ["Codex's sandbox doesn't work here, so its agents could change anything: "
                "open Codex once and set the sandbox up"]
    return []


def unknown_models(wanted: Sequence[str]) -> list[str]:
    """The models Codex says this person doesn't have, and those they do. Asking uses no
    tokens. If it can't say, nothing is wrong yet: a call with such a model stops."""
    codex = find()
    have = codex_models(codex) if codex is not None else []
    if not have:
        return []
    return [f"Codex has no model called {model} for you. It has {', '.join(have)}"
            for model in dict.fromkeys(wanted) if model not in have]


def ask(role: Role, prompt: str, answer_format: Mapping[str, Any], *, folder: Path,
        log: RunLog) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Run the agent in `folder`. Returns its answer, the tokens it used and, if there
    is no answer, why. Either way the caller logs the tokens first.

    Raises:
        AgentStopped: It could not finish, so there may be no count.
    """
    codex = find()
    if codex is None:
        raise AgentStopped(f"could not start the {role.speaker.value}: Codex isn't installed")
    edits = "Edit" in role.tools
    watch = _Watch(log, role.speaker, folder, edits)
    began = time.monotonic()
    with tempfile.TemporaryDirectory() as temporary:
        wanted = Path(temporary, "answer-format.json")
        wanted.write_text(json.dumps(answer_format), encoding="utf-8")
        command = [
            *codex, "exec", "--json", "--model", role.model,
            "-c", f"model_reasoning_effort={role.effort}",
            "--sandbox", "workspace-write" if edits else "read-only", *_sandbox(),
            # Only the work copy: not the temporary folders it would add by itself.
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "-c", "web_search=disabled",
            # Leave out this person's own settings, rules and saved sessions.
            "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "-c", "project_doc_max_bytes=0", "-c", f"developer_instructions={_RULES}",
            *(part for name in _OFF for part in ("--disable", name)),
            "--output-schema", str(wanted), "--cd", str(folder), "-",
        ]
        said = run_agent(command, prompt, role, folder, watch.add, _environment())
    if watch.failed or not watch.finished:
        reason = watch.failed or watch.error or said or "it gave no reason"
        raise AgentStopped(f"the {role.speaker.value} stopped: {reason}")
    log.write(Speaker.ASTROMECH, f"The {role.speaker.value} finished in "
                                 f"{time.monotonic() - began:.0f}s")
    try:
        answer = json.loads(watch.last)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        return None, watch.usage, "there was no answer in the format asked for"
    return answer, watch.usage, ""


class _Watch:
    """Follows one agent's output, and puts what matters in the run's log."""

    def __init__(self, log: RunLog, speaker: Speaker, folder: Path, edits: bool) -> None:
        self._log = log
        self._speaker = speaker
        self._folder = folder
        self._tree = tree_id(folder) if edits else None  # the code as last logged
        self._said = ""
        self.last = ""  # the last thing it said, which is its answer
        self.usage: dict[str, Any] = {}
        self.finished = False
        self.failed = ""
        self.error = ""

    def add(self, line: str) -> None:
        try:
            event = json.loads(line)
            kind = event["type"]
            if kind == "item.completed":
                self._add_item(event["item"])
            elif kind == "turn.completed":
                self.finished, self.usage = True, event.get("usage") or {}
            elif kind == "turn.failed":
                self.failed = str(event["error"]["message"])
            elif kind == "error":  # it may still get over this one
                self.error = str(event["message"])
        except (ValueError, TypeError, KeyError, AttributeError):
            if line.strip():  # the log is only for watching, so this never stops a run
                self._write(f"Could not read a line of output from the {self._speaker.value}",
                            Level.WARNING, Speaker.ASTROMECH)

    def _add_item(self, item: Mapping[str, Any]) -> None:
        kind = item["type"]
        if kind == "agent_message":
            self._said = self.last = item["text"].strip()
            for what in checking(self._said):
                self._write(f"CHECKING: {what}")
        elif kind == "command_execution":
            typed = _typed(item["command"])
            if not only_looks(typed):
                failed = "" if item.get("exit_code") == 0 else " (it failed)"
                self._write(f"RAN: {typed}{failed}", Level.WARNING)
                self._show_changes()
        elif kind == "file_change":
            self._show_changes()

    def _show_changes(self) -> None:
        """What is different in the work copy since the last look."""
        if self._tree is None:
            return
        try:
            now = tree_id(self._folder)
            change = difference(self._folder, self._tree, now) if now != self._tree else ""
        except PreIssuanceFailure:
            return  # only for watching: the run looks at the code itself afterwards
        self._tree = now
        if change and self._said:
            self._write(f"SAYS: {self._said}")
        for part in re.split(r"^diff --git .*\n", change, flags=re.MULTILINE)[1:]:
            self._write(_one_file(part))

    def _write(self, message: str, level: Level = Level.INFO,
               by: Speaker | None = None) -> None:
        self._log.write(by or self._speaker, message, level)


def _one_file(change: str) -> str:
    """One file's part of a Git difference, as the log shows it."""
    head, _, body = change.partition("\n@@")
    names = dict(re.findall(r"^(---|\+\+\+) (.*?)\t?$", head, flags=re.MULTILINE))
    old, new = names.get("---", "/dev/null"), names.get("+++", "/dev/null")
    what = "WRITE" if old == "/dev/null" else "DELETE" if new == "/dev/null" else "EDIT"
    name = (old if what == "DELETE" else new).strip('"')[2:]
    lines = [f"  {line[0]} {line[1:]}" for line in body.splitlines()[1:]
             if line[:1] in ("+", "-")]
    return "\n".join([f"{what}: {name}", *lines])


def _typed(command: str) -> str:
    """What it ran, without the shell that every command is given to."""
    inside = _SHELL.sub("", command.strip())
    if inside != command.strip() and len(inside) > 1 and inside[0] == inside[-1] in ("'", '"'):
        inside = inside[1:-1]
    return inside.strip()


def only_looks(typed: str) -> bool:
    """Whether a command surely only reads. When in doubt it doesn't, so it is logged."""
    if _COULD_HIDE.search(typed):
        return False
    for part in re.split(r"\|\||&&|[;|&\r\n]+", typed):
        words = part.split()
        if not words:
            continue
        name = words[0].lower().removesuffix(".exe")
        if name == "git":
            if len(words) < 2 or words[1] not in _GIT_LOOKS:
                return False
        elif name not in _LOOKS:
            return False
    return True


def _sandbox() -> list[str]:
    """Which of its sandboxes to use on Windows. The stronger one has to be set up by an
    administrator, so it is only used where this person already has it."""
    if os.name != "nt":
        return []
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        settings = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
        kind = settings["windows"]["sandbox"]
    except (OSError, ValueError, KeyError, TypeError):
        kind = None
    return ["-c", f"windows.sandbox={'elevated' if kind == 'elevated' else 'unelevated'}"]


def _environment() -> dict[str, str]:
    """This process's environment, without settings that change what Codex does."""
    return {name: value for name, value in clean_environment().items()
            if name == "CODEX_HOME" or not name.startswith(("CODEX", "OPENAI"))}


def _worked(command: Sequence[str]) -> bool:
    done = ask_tool(command, _environment())
    return done is not None and done.returncode == 0
