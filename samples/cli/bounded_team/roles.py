"""The team and the limits it works under. Nothing here is about one project.

These are the starting choices. They are copied into every contract, so the
owner approves them with the job, and the later runbooks use the contract's
copy. Changing this file never changes a contract that already exists.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from astromech.models import Choice, Details, Parameter
from astromech.operations import PreIssuanceFailure

from . import codex, gemini, grok
from .agent import CLAUDE_CODE, CODEX, GEMINI, GROK, Role, not_ready
from .runlog import Speaker


@dataclass(frozen=True)
class Crew:
    """One AI's models for every role."""

    planner: Role
    coder: Role
    enforcer: Role
    code_reviewer: Role
    release_manager: Role
    lens_reviewer: Role  # each of the three Lens Temper reviewers, under its own name

    @property
    def team(self) -> tuple[Role, ...]:
        """Who works once the contract is approved."""
        return self.coder, self.enforcer, self.code_reviewer, self.release_manager


_OPUS = "claude-opus-5-6"
_SONNET = "claude-sonnet-5-6"
_READ = ("Read", "Grep", "Glob")
_SOL = "gpt-6.2-sol"
_OLDER_SOL = "gpt-6.1-sol"
_LOOK = ("Commands",)  # Codex has no others: its sandbox holds it instead
_GROK = "grok-4.7"
_OLDER_GROK = "grok-4.6"
# Every plan has these two. Their names end with the effort.
_HELIUM = "gemini-helium-high"
_HYDROGEN = "gemini-4-hydrogen-medium"

# The Coder has a different model from its reviewers, so they are less likely to share
# a blind spot.
CREWS = {
    CLAUDE_CODE: Crew(
        Role(Speaker.PLANNER, _OPUS, "high", _READ, minutes=15, dollars=3),
        Role(Speaker.CODER, _SONNET, "medium", (*_READ, "Edit", "Write"),
             minutes=30, dollars=5),
        Role(Speaker.ENFORCER, _OPUS, "high", _READ, minutes=15, dollars=3),
        Role(Speaker.CODE_REVIEWER, _OPUS, "high", _READ, minutes=15, dollars=3),
        Role(Speaker.RELEASE_MANAGER, _OPUS, "high", _READ, minutes=15, dollars=3),
        Role(Speaker.IMPLEMENTATION_LENS, _OPUS, "high", _READ, minutes=15, dollars=3)),
    CODEX: Crew(
        Role(Speaker.PLANNER, _SOL, "high", _LOOK, 15, 0, CODEX),
        Role(Speaker.CODER, _OLDER_SOL, "medium", (*_LOOK, "Edit"), 30, 0, CODEX),
        Role(Speaker.ENFORCER, _SOL, "high", _LOOK, 15, 0, CODEX),
        Role(Speaker.CODE_REVIEWER, _SOL, "high", _LOOK, 15, 0, CODEX),
        Role(Speaker.RELEASE_MANAGER, _SOL, "high", _LOOK, 15, 0, CODEX),
        Role(Speaker.IMPLEMENTATION_LENS, _SOL, "high", _LOOK, 15, 0, CODEX)),
    GROK: Crew(
        Role(Speaker.PLANNER, _GROK, "high", _READ, 15, 0, GROK),
        Role(Speaker.CODER, _OLDER_GROK, "medium", (*_READ, "Edit", "Write"), 30, 0, GROK),
        Role(Speaker.ENFORCER, _GROK, "high", _READ, 15, 0, GROK),
        Role(Speaker.CODE_REVIEWER, _GROK, "high", _READ, 15, 0, GROK),
        Role(Speaker.RELEASE_MANAGER, _GROK, "high", _READ, 15, 0, GROK),
        Role(Speaker.IMPLEMENTATION_LENS, _GROK, "high", _READ, 15, 0, GROK)),
    GEMINI: Crew(
        Role(Speaker.PLANNER, _HELIUM, "high", ("Read",), 15, 0, GEMINI),
        Role(Speaker.CODER, _HYDROGEN, "medium", ("Read", "Edit", "Write"), 30, 0, GEMINI),
        Role(Speaker.ENFORCER, _HELIUM, "high", ("Read",), 15, 0, GEMINI),
        Role(Speaker.CODE_REVIEWER, _HELIUM, "high", ("Read",), 15, 0, GEMINI),
        Role(Speaker.RELEASE_MANAGER, _HELIUM, "high", ("Read",), 15, 0, GEMINI),
        Role(Speaker.IMPLEMENTATION_LENS, _HELIUM, "high", ("Read",), 15, 0, GEMINI)),
}
# What the panel calls each model above. A new one needs its name here.
_NAMES = {
    _OPUS: "Opus 5.6", _SONNET: "Sonnet 5.6",
    _SOL: "GPT-6.2 Sol", _OLDER_SOL: "GPT-6.1 Sol",
    _GROK: "Grok 4.7", _OLDER_GROK: "Grok 4.6",
    _HELIUM: "Gemini Helium", _HYDROGEN: "Gemini Hydrogen",
}
# The AIs whose models can be set for each role, and how those settings' names begin.
_PREFIX = {CLAUDE_CODE: "claude", CODEX: "codex"}


def _details(models: str, title: str, maker: str) -> Details:
    """Who does what in this AI's usual team, for the panel."""
    team = CREWS[models]
    everyone = (team.planner, *team.team, team.lens_reviewer)
    writers = [role.speaker.value for role in everyone if "Edit" in role.tools]
    note = f"Only the {' and the '.join(writers)} can change files."
    return Details(title, f"Made by {maker}", tuple(
        ("Lens Temper" if role is team.lens_reviewer else role.speaker.value,
         _NAMES[role.model], f"{role.effort} effort") for role in everyone),
        f"Its usual models. {note}" if models in _PREFIX else note)


# Plan asks for one of them, and writes it in the contract for the other runbooks.
MODELS = Parameter(
    "models", "Which AI does the work", default=CLAUDE_CODE, choices=(
        Choice(CLAUDE_CODE, "AN-C2",
               "Claude Code. Sonnet 5.6 codes, Opus 5.6 does the rest, unless you set them.",
               _details(CLAUDE_CODE, "Claude Code", "Anthropic"), not_ready),
        Choice(CODEX, "C0-DX",
               "Codex. GPT-6.1 Sol codes, GPT-6.2 Sol does the rest, unless you set them.",
               _details(CODEX, "Codex", "OpenAI"), codex.not_ready),
        Choice(GROK, "GR-0K", "Grok. Grok 4.6 codes, Grok 4.7 does the rest.",
               _details(GROK, "Grok", "xAI"), grok.not_ready),
        Choice(GEMINI, "GM-N1", "Gemini. Gemini Hydrogen codes, Gemini Helium does the rest.",
               _details(GEMINI, "Gemini", "Google"), gemini.not_ready),
    ))

# Each role's model can be set, for each AI on its own, so that changing AI never hands
# one a model that only the other has. Grok's and Gemini's can't be set yet.
# The name's end, who it is, and its place in a Crew.
_CAN_SET = (
    ("planner", "the Planner", "planner"),
    ("coder", "the Coder", "coder"),
    ("enforcer", "the Enforcer", "enforcer"),
    ("code-reviewer", "the Code Reviewer", "code_reviewer"),
    ("release-manager", "the Release Manager", "release_manager"),
    ("lens-temper", "the Lens Temper reviewers", "lens_reviewer"),
)
ROLE_MODELS = tuple(
    Parameter(f"{prefix}-{ending}",
              f"The model for {who}, with {models}. Left empty: "
              f"{getattr(CREWS[models], place).model}")
    for models, prefix in _PREFIX.items() for ending, who, place in _CAN_SET)
# It goes on a command line, which on Windows can pass through a .cmd file.
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/\[\]-]*")

# A reviewer's first look is free. After that, every look that isn't clean is a strike,
# for an old problem or a new one. All the judges share one count, so Build always ends.
STRIKES = 3
# It also asks once a round has spent this much, at list price. What has begun is finished.
DOLLARS = 15
# The other AIs count tokens, not dollars. What it had read before in the same call is left out.
TOKENS = 1_500_000
# The second round needs the owner's yes. There isn't a third.
ROUNDS = 2
# The most goes at the code a round can take: one for each strike, and one for each free
# first look. By Round 2 at least one judge has had its first look.
_JUDGES = 3
GOES = (_JUDGES + STRIKES, _JUDGES - 1 + STRIKES)
# The most goes there can be between two strikes: each free first look, and then one more.
TRIES = (_JUDGES + 1, _JUDGES)
# How many times, over a whole run, to ask again after an answer that can't be used.
RETRIES = 2


def crew(models: str, parameters: Mapping[str, str] | None = None) -> Crew:
    """The AI's usual team, with the models that Plan's parameters set."""
    if models not in CREWS:
        raise PreIssuanceFailure(
            f"start a new run with --models {' or '.join(CREWS)}, not {models or 'nothing'}")
    team = CREWS[models]
    if models not in _PREFIX:
        return team
    for ending, _, place in _CAN_SET:
        name = f"{_PREFIX[models]}-{ending}"
        if model := (parameters or {}).get(name, "").strip():
            if not _MODEL_NAME.fullmatch(model):
                raise PreIssuanceFailure(f"{name}: {model!r} isn't the name of a model")
            if models == CLAUDE_CODE and "claude-" not in model:
                raise PreIssuanceFailure(
                    f"{name}: give the full name of a Claude model, such as {_OPUS}, not {model}")
            team = replace(team, **{place: replace(getattr(team, place), model=model)})
    return team


def terms(run_id: str, repo: str, branch: str, models: str = CLAUDE_CODE,
          parameters: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The part of a contract the Planner has no say in: the team and its limits,
    and the project's repo and branch."""
    team = crew(models, parameters)
    minutes, dollars, more_dollars = _most_it_could_use(team)
    # A crew that can't be held to dollars has none.
    cost = ({"dollars": DOLLARS, "most_dollars": dollars, "more_dollars": more_dollars}
            if dollars else {"tokens": TOKENS})
    return {
        "models": models,
        "team": [
            {"role": role.speaker.value, "model": role.model, "effort": role.effort,
             "tools": list(role.tools), "minutes": role.minutes, "dollars": role.dollars}
            for role in team.team
        ],
        "limits": {"strikes": STRIKES, "rounds": ROUNDS, "retries": RETRIES,
                   "most_minutes": minutes, **cost},
        "publish": {"repo": repo, "branch": f"bounded-team/{run_id}", "into": branch},
    }


def approved_role(contract: Mapping[str, Any], speaker: Speaker) -> Role:
    """This team member, with the model and limits the owner approved."""
    member = next(m for m in contract["team"] if m["role"] == speaker.value)
    return Role(speaker, member["model"], member["effort"], tuple(member["tools"]),
                member["minutes"], member["dollars"], contract.get("models", CLAUDE_CODE))


def _most_it_could_use(crew: Crew) -> tuple[float, float, float]:
    """The longest (in minutes) and dearest (in dollars) the team could be without
    asking, and the dollars that a yes to Round 2 could add.

    Every retry goes to the slowest and dearest role. The Release Manager is asked
    twice: for its checklist, then for its verdict.
    """
    def dearest(goes: int) -> float:
        # The last go may begin just before the dollars run out.
        return min(goes * one_go, DOLLARS + one_go)

    builders = [crew.coder, crew.enforcer, crew.code_reviewer]
    one_go = sum(role.dollars for role in builders)
    minutes = (GOES[0] * sum(role.minutes for role in builders)
               + RETRIES * max(role.minutes for role in crew.team)
               + 2 * crew.release_manager.minutes)
    dollars = (dearest(GOES[0])
               + RETRIES * max(role.dollars for role in crew.team)
               + 2 * crew.release_manager.dollars)
    return minutes, dollars, dearest(GOES[1])
