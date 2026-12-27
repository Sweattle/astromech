"""The models a role can be given: what people call each one, and which are older."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import replace

from astromech.models import Model

# From the least to the most. An AI's own list can have others, which aren't for a team.
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
CLAUDE_EFFORTS = EFFORTS[:5]

# Claude Code can't list its models, so these are here, newest first. A new one goes at the
# top of its line.
_CLAUDE = {
    "claude-fable-5-2": "Hardest reasoning and very long jobs",
    "claude-opus-5-6": "Long coding jobs",
    "claude-sonnet-5-6": "Best mix of speed and intelligence",
    "claude-haiku-5-5": "Fastest, for simple work",
    "claude-fable-5-1": "", "claude-fable-5": "",
    "claude-opus-5-5": "", "claude-opus-5": "", "claude-opus-4-8": "", "claude-opus-4-7": "",
    "claude-sonnet-5-5": "", "claude-sonnet-5": "",
}


def claude_models() -> list[Model]:
    return with_older([Model(model, name_of(model), says, CLAUDE_EFFORTS)
                       for model, says in _CLAUDE.items()])


def name_of(model: str) -> str:
    """What people call it: claude-opus-5-6 is Opus 5.6, and gpt-6.2-sol is GPT-6.2 Sol."""
    words, version = _parts(model)
    if words[0] == "gpt":
        return " ".join([f"GPT-{version}", *(word.title() for word in words[1:])])
    line = " ".join(word.title() for word in words)
    # Gemini's number is the family's, and its own tool leaves it out.
    return line if words[0] == "gemini" or not version else f"{line} {version}"


def with_older(models: Iterable[Model]) -> list[Model]:
    """These models, where an older one says which is the newest."""
    every = list(models)
    newest: dict[tuple[str, ...], str] = {}
    for model in sorted(every, key=lambda model: _numbers(_parts(model.value)[1])):
        newest[_parts(model.value)[0]] = model.value
    return [model if (newer := newest[_parts(model.value)[0]]) == model.value
            else replace(model, newer=newer) for model in every]


def missing(wanted: Sequence[str], have: Sequence[str], says: str) -> list[str]:
    """What to say of each model that isn't there. With no list, nothing is wrong yet."""
    return [says.format(model) for model in dict.fromkeys(wanted) if have and model not in have]


def _parts(model: str) -> tuple[tuple[str, ...], str]:
    """The words of a model's name, which are its line, and its version."""
    words = model.removeprefix("claude-").split("-")
    return (tuple(word for word in words if not re.fullmatch(r"[\d.]+", word)),
            ".".join(word for word in words if re.fullmatch(r"[\d.]+", word)))


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.findall(r"\d+", version))
