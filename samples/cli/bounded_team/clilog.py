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


def keeping(
    log: RunLog, speaker: Speaker, cli: str, add: Callable[[str], None],
) -> Callable[[str], None]:
    """`add`, but each line is also kept in this run's file for `cli`, such as "codex"."""
    stream = RunLog(log.path.with_suffix(f".{cli}{SUFFIX}"))

    def keep(line: str) -> None:
        with suppress(Exception):  # watching must never stop a run
            if text := readable(line):
                with _WRITING:
                    stream.write(speaker, text)
        add(line)

    return keep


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
