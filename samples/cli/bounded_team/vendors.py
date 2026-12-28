"""The AIs that can do the work, and what each of them offers.

This is the only place that picks between them. A new AI needs a line in `VENDORS`, and
a crew and a choice in roles.py.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from astromech.opencode import DEEPSEEK, QWEN

from . import agent, codex, copilot, gemini, grok, opencode
from .agent import (
    CLAUDE_CODE, CODEX, COPILOT, GEMINI, GROK, NEW_TOKENS, AgentStopped, Call, Role, ask_claude, count,
    log_tokens, problems_in,
)
from .agentlog import EXPLAIN, KEEP_POSTED
from .runlog import RunLog


@dataclass(frozen=True)
class Vendor:
    """What one AI offers. The command to run is only for Claude Code."""

    ask: Callable[[Call], dict[str, Any]]
    problems: Callable[[Sequence[str]], list[str]]  # what stops a run, given Claude's command
    unknown_models: Callable[[Sequence[str]], list[str]]  # those this person doesn't have


class _Asks(Protocol):
    """How an AI that counts tokens is asked. It adds the tokens to `results`."""

    def __call__(self, role: Role, prompt: str, answer_format: Mapping[str, Any], *,
                 folder: Path, log: RunLog, results: list[dict[str, Any]]) -> dict[str, Any]: ...


def _counted(name: str, ask_it: _Asks) -> Callable[[Call], dict[str, Any]]:
    """Ask, and tell the log and `used` how many tokens it took."""
    def asked(call: Call) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        try:
            return ask_it(call.role, call.prompt, call.answer_format, folder=call.folder,
                          log=call.log, results=results)
        finally:  # a call that failed has used tokens too
            result = results[-1] if results else {}
            log_tokens(call, name, result)
            usage = result.get("usage")
            if isinstance(usage, dict) and (new := count(usage, NEW_TOKENS)):
                call.used(new)
    return asked


VENDORS = {
    CLAUDE_CODE: Vendor(
        ask_claude, lambda claude: problems_in(lambda: agent.not_ready(claude)),
        lambda wanted: []),  # it has no list
    CODEX: Vendor(
        _counted("Codex", codex.ask), lambda claude: codex.problems(), codex.unknown_models),
    COPILOT: Vendor(
        _counted("Copilot", copilot.ask), lambda claude: problems_in(copilot.not_ready),
        copilot.unknown_models),
    GROK: Vendor(
        _counted("Grok", grok.ask), lambda claude: problems_in(grok.not_ready),
        grok.unknown_models),
    GEMINI: Vendor(
        _counted("Gemini", gemini.ask), lambda claude: problems_in(gemini.not_ready),
        gemini.unknown_models),
    QWEN: Vendor(
        _counted("Qwen", opencode.ask),
        lambda claude: problems_in(lambda: opencode.not_ready(QWEN)),
        lambda wanted: opencode.unknown_models(QWEN, wanted)),
    DEEPSEEK: Vendor(
        _counted("DeepSeek", opencode.ask),
        lambda claude: problems_in(lambda: opencode.not_ready(DEEPSEEK)),
        lambda wanted: opencode.unknown_models(DEEPSEEK, wanted)),
}


def vendor(models: str) -> Vendor | None:
    """The AI a contract or a parameter names, if there is one. No name means Claude Code."""
    return VENDORS.get(models or CLAUDE_CODE)


def ask(
    role: Role,
    prompt: str,
    answer_format: Mapping[str, Any],
    *,
    folder: Path,
    log: RunLog,
    attempt: int | None = None,
    spent: Callable[[float], None] = lambda dollars: None,
    used: Callable[[int], None] = lambda tokens: None,
    claude: Sequence[str] = ("claude",),
) -> dict[str, Any]:
    """Run the agent in `folder` and return its answer.

    `answer_format` is a JSON Schema. It controls the shape of the answer, not
    whether the answer makes sense: the caller must check that itself.

    However the call ends, the log gets the tokens it used and, in Build, which
    attempt it was. `spent` is told what it cost, if Claude Code says, and `used` how
    many tokens any other AI used, without what it had read before.
    """
    picked = VENDORS.get(role.models)
    if picked is None:
        raise AgentStopped(f"there is no AI called {role.models}")
    if role.progress:
        prompt = f"{prompt}\n\n{EXPLAIN if 'Edit' in role.tools else KEEP_POSTED}"
    return picked.ask(Call(role, prompt, answer_format, folder, log, attempt, spent, used, claude))
