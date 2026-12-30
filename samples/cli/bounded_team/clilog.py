"""Each CLI's own stream: what it says, runs and gets back, apart from the run's log.

Each run keeps one file for each CLI beside its log, such as `<run id>.codex.cli`. It is
laid out like the log, so Scomp Trace reads it the same way, and it is never part of the
log. Only the latest job's files are kept: a new Plan removes the older ones.

It is for watching only, so nothing that goes wrong here stops a run. It can hold whole
files that an agent read, so treat it as private.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from threading import Lock
from typing import Any

from .runlog import RunLog, Speaker

SUFFIX = ".cli"
_MOST_LINES = 200  # of one thing, such as the output of one command
_WRITING = Lock()  # reviewers can run at the same time, and share a file


def keeping(log: RunLog, speaker: Speaker, cli: str, add: Callable[[str], None]) -> Keep:
    """`add`, but each line is also kept in this run's file for `cli`, such as "codex"."""
    return Keep(RunLog(log.path.with_suffix(f".{cli}{SUFFIX}")), speaker, add)


class Keep:
    """What `keeping` returns, for one call."""

    def __init__(self, stream: RunLog, speaker: Speaker, add: Callable[[str], None]) -> None:
        self._stream = stream
        self._speaker = speaker
        self._add = add
        self._held: list[str] = []  # pieces of a Gemini message that isn't done

    def __call__(self, line: str) -> None:
        with suppress(Exception):  # watching must never stop a run
            piece = _piece(line)
            if piece is None or (piece[1] is None and not (piece[0] and self._held)):
                self._write(readable(line))
            else:
                done, text = piece
                self._held.append(text or "")
                if done:
                    self._write_held()
        self._add(line)

    def finish(self) -> None:
        """Keep what was begun and never done. Call it when the call has ended."""
        with suppress(Exception):
            self._write_held()

    def _write_held(self) -> None:
        text = "".join(self._held)
        self._held.clear()
        if text.strip():
            self._write(_short(text))

    def _write(self, text: str) -> None:
        if text:
            with _WRITING:
                self._stream.write(self._speaker, text)


def _piece(line: str) -> tuple[bool, str | None] | None:
    """For a piece of Gemini's text, whether it is the last one, and its text if it has any.
    None for any other line."""
    try:
        event = json.loads(line)
        if "type" in event or event["event"] != "step_update":
            return None
        step = event["step_update"]
        state, text = step["state"], step.get("text_delta")
        if step["step_type"] != "agent_response" or state not in ("ACTIVE", "DONE"):
            return None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if text is not None and not isinstance(text, str):
        return None
    return state == "DONE", text


def forget_older(state: Path, run_id: str) -> None:
    """Remove every CLI file but this run's."""
    with suppress(OSError):
        for file in state.glob(f"*{SUFFIX}"):
            if file.is_file() and not file.name.startswith(f"{run_id}."):
                file.unlink()


def readable(line: str) -> str:
    """One line of a CLI's output, as text. A line this doesn't know is kept as it came."""
    try:
        event = json.loads(line)
        parts = _parts(event)
    except (ValueError, TypeError, KeyError, AttributeError):
        return line.strip()
    if parts is None:
        return line.strip()
    return "\n".join(_short(part) for part in parts if part.strip())


def _parts(event: Any) -> list[str] | None:
    """What an event holds that is worth reading, or None if this doesn't know it."""
    if "type" not in event:
        return _gemini_tool(event)
    kind = event["type"]
    if kind in ("assistant", "user"):  # Claude Code and Grok
        content = event["message"]["content"]
        if isinstance(content, str):
            return [content]
        return [_block(block) for block in content]
    if kind == "item.completed":  # Codex
        item = event["item"]
        what = item["type"]
        if what == "agent_message":
            return [item["text"]]
        if what == "reasoning":
            return [f"THINKS: {item['text']}"]
        if what == "command_execution":
            code = item.get("exit_code")
            return [f"$ {item['command']}", str(item.get("aggregated_output") or ""),
                    "" if code == 0 else f"(exit code {code})"]
        if what == "file_change":
            return [f"{change.get('kind', 'change')}: {change.get('path')}"
                    for change in item["changes"]]
    if kind == "item.started":
        return []  # it comes again, complete
    if kind == "assistant.message":  # Copilot
        return [str(event["data"].get("content") or "")]
    if kind == "tool.execution_start":
        data = event["data"]
        return [f"> {data['toolName']}", json.dumps(data.get("arguments") or {})]
    if kind == "tool.execution_complete":
        data = event["data"]
        return [f"{'<' if data.get('success') else 'FAILED'} "
                f"{json.dumps(data.get('result') or data.get('error') or {})}"]
    return None


def _gemini_tool(event: Any) -> list[str] | None:
    """A Gemini tool step, or None if this isn't one that it knows."""
    if event["event"] != "step_update":
        return None
    step = event["step_update"]
    if step["step_type"] != "tool":
        return None
    state = step["state"]
    if state == "ACTIVE":
        return []  # it comes again, when it ends
    if state not in ("DONE", "ERROR"):
        return None
    name, details = step["tool_name"], step["tool_info"]
    if not isinstance(name, str) or not name:
        return None
    shown = ["\n".join([f"> {name}", *(f"  {key}: {value}"
                                       for key, value in details["parameters"].items())])]
    if state == "ERROR":
        error = details["error"]
        reason = error["message"] if isinstance(error, dict) else error
        if not isinstance(reason, str) or not reason:
            return None
        shown.append(f"FAILED {reason}")
    return shown


def _block(block: Any) -> str:
    """One block of a Claude Code or Grok message."""
    kind = block["type"]
    if kind == "text":
        return str(block["text"])
    if kind == "thinking":
        said = str(block.get("thinking") or "")
        return f"THINKS: {said}" if said else ""
    if kind == "tool_use":
        given = block.get("input") or {}
        return "\n".join([f"> {block['name']}",
                          *(f"  {name}: {value}" for name, value in given.items())])
    if kind == "tool_result":
        back = block.get("content")
        if isinstance(back, list):
            back = "\n".join(str(one.get("text", one)) for one in back)
        return f"{'FAILED' if block.get('is_error') else '<'} {back}"
    return json.dumps(block)


def _short(text: str) -> str:
    lines = text.splitlines()
    if len(lines) <= _MOST_LINES:
        return text
    return "\n".join([*lines[:_MOST_LINES], f"... {len(lines) - _MOST_LINES} more lines"])
