"""The team and the limits it works under. Nothing here is about one project.

These are the starting choices. They are copied into every contract, so the
owner approves them with the job, and the later runbooks use the contract's
copy. Changing this file never changes a contract that already exists.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from typing import Any

from astromech.models import Choice, CrewRole, Details, Model, Parameter
from astromech.operations import PreIssuanceFailure
from astromech.opencode import DEEPSEEK, QWEN, SetupError, read, setup_path, usual

from . import codex, copilot, gemini, grok, opencode
from .agent import CLAUDE_CODE, CODEX, COPILOT, GEMINI, GROK, Role, not_ready
from .modellist import CLAUDE_EFFORTS, EFFORTS, claude_models, name_of
from .runlog import Speaker


@dataclass(frozen=True)
class Crew:
    """The model for every role. In Splice's, each role can have another AI."""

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
# The Qwen and DeepSeek droids are one model each, for every role: what the Droid setup
# starts them with. If it has been given another, `_team_of` uses that.
_BASEALT = usual(QWEN)
_DEEPSEEK_FREE = usual(DEEPSEEK)

# Not an AI: each role can have any of them.
SPLICE = "Splice"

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
    COPILOT: Crew(
        Role(Speaker.PLANNER, _SOL, "high", _READ, 15, 0, COPILOT),
        Role(Speaker.CODER, _OLDER_SOL, "medium", (*_READ, "Edit", "Write"), 30, 0, COPILOT),
        Role(Speaker.ENFORCER, _SOL, "high", _READ, 15, 0, COPILOT),
        Role(Speaker.CODE_REVIEWER, _SOL, "high", _READ, 15, 0, COPILOT),
        Role(Speaker.RELEASE_MANAGER, _SOL, "high", _READ, 15, 0, COPILOT),
        Role(Speaker.IMPLEMENTATION_LENS, _SOL, "high", _READ, 15, 0, COPILOT)),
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
    # These two are one model for every role, at the effort both of its models have.
    QWEN: Crew(
        Role(Speaker.PLANNER, _BASEALT, "high", _READ, 15, 0, QWEN),
        Role(Speaker.CODER, _BASEALT, "high", (*_READ, "Edit", "Write"), 30, 0, QWEN),
        Role(Speaker.ENFORCER, _BASEALT, "high", _READ, 15, 0, QWEN),
        Role(Speaker.CODE_REVIEWER, _BASEALT, "high", _READ, 15, 0, QWEN),
        Role(Speaker.RELEASE_MANAGER, _BASEALT, "high", _READ, 15, 0, QWEN),
        Role(Speaker.IMPLEMENTATION_LENS, _BASEALT, "high", _READ, 15, 0, QWEN)),
    DEEPSEEK: Crew(
        Role(Speaker.PLANNER, _DEEPSEEK_FREE, "high", _READ, 15, 0, DEEPSEEK),
        Role(Speaker.CODER, _DEEPSEEK_FREE, "high", (*_READ, "Edit", "Write"), 30, 0, DEEPSEEK),
        Role(Speaker.ENFORCER, _DEEPSEEK_FREE, "high", _READ, 15, 0, DEEPSEEK),
        Role(Speaker.CODE_REVIEWER, _DEEPSEEK_FREE, "high", _READ, 15, 0, DEEPSEEK),
        Role(Speaker.RELEASE_MANAGER, _DEEPSEEK_FREE, "high", _READ, 15, 0, DEEPSEEK),
        Role(Speaker.IMPLEMENTATION_LENS, _DEEPSEEK_FREE, "high", _READ, 15, 0, DEEPSEEK)),
}
CREWS[SPLICE] = CREWS[CLAUDE_CODE]  # what it starts from
# What the `crew` parameter calls each role, and what it does.
_JOBS = {
    "planner": "Writes the plan",
    "coder": "Writes the code",
    "enforcer": "Checks the requirements",
    "code-reviewer": "Reviews the code",
    "release-manager": "Checks the result",
    "lens-reviewer": "Reviews the plan",
}


def _choice(models: str, droid: str, title: str, maker: str, check: Callable[[], str],
            find_models: Callable[[], Sequence[Model]]) -> Choice:
    """This AI for the panel, with who does what in its usual team."""
    team = CREWS[models]
    crew = _crew_for_panel(team)
    return Choice(
        models, droid,
        f"{title}. {name_of(plain_model(team.coder))} codes, {name_of(plain_model(team.planner))} does "
        "the rest, unless you change them.",
        Details(title, f"Made by {maker}", _rows(crew), f"Its usual models. {_who_writes(team)}"),
        crew=crew, check=check, models=find_models)


def _server_choice(models: str, droid: str, title: str, maker: str) -> Choice:
    """One that runs through the OpenCode server. Its model can change in the Droid setup
    while the panel is open, so the words don't name it."""
    return replace(
        _choice(models, droid, title, maker,
                lambda: opencode.not_ready(models), lambda: opencode.models(models)),
        description=f"{title}. The model in the Droid setup does all of the work, unless you "
                    "change a role's.")


def _splice() -> Choice:
    """The choice that isn't an AI. It has no check: the panel uses those of the AIs in it."""
    team = CREWS[SPLICE]
    crew = tuple(replace(one, ai=getattr(team, _place(one.value)).models)
                 for one in _crew_for_panel(team))
    return Choice(
        SPLICE, "5P-LC", "Splice. Each role can have a different AI.",
        Details("Splice", "An AI for each role", _rows(crew),
                f"What it starts from. {_who_writes(team)}"), crew=crew)


def _not_wired(droid_value: str, droid: str, maker: str) -> Choice:
    """A droid that has its key, and nothing to run yet. It has no team, and the panel
    holds Run while it is picked."""
    return Choice(
        droid_value, droid, f"{droid_value}. Not wired up yet.",
        Details(droid_value, f"Made by {maker}", note="It can't run a job yet."),
        check=lambda: f"{droid_value} isn't wired up yet. Pick another droid.")


def _crew_for_panel(team: Crew) -> tuple[CrewRole, ...]:
    return tuple(_for_panel(name, job, getattr(team, _place(name))) for name, job in _JOBS.items())


def _rows(crew: Sequence[CrewRole]) -> tuple[tuple[str, ...], ...]:
    return tuple((one.name, name_of(one.model), f"{one.effort} effort") for one in crew)


def _who_writes(team: Crew) -> str:
    writers = [role.speaker.value for role in (team.planner, *team.team) if "Edit" in role.tools]
    return f"Only the {' and the '.join(writers)} can change files."


def _for_panel(name: str, job: str, role: Role) -> CrewRole:
    # Three reviewers share the last role, each with a name of its own.
    shown = "Lens Temper" if name == "lens-reviewer" else role.speaker.value
    return CrewRole(name, shown, job, plain_model(role), role.effort,
                    "coder" if name in ("enforcer", "code-reviewer") else "")


def plain_model(role: Role) -> str:
    """Its model, without the effort that Gemini's names end with."""
    return role.model.removesuffix(f"-{role.effort}") if role.models == GEMINI else role.model


def _place(name: str) -> str:
    return name.replace("-", "_")


# Plan asks for one of them, and writes it in the contract for the other runbooks.
MODELS = Parameter(
    "models", "Which AI does the work", default=CLAUDE_CODE, choices=(
        _choice(CLAUDE_CODE, "CC-2", "Claude Code", "Anthropic", not_ready, claude_models),
        _choice(CODEX, "C0-DX", "Codex", "OpenAI", codex.not_ready, codex.models),
        _choice(COPILOT, "C0-PLT", "Copilot", "GitHub", copilot.not_ready, copilot.models),
        _choice(GROK, "GR-0K", "Grok", "xAI", grok.not_ready, grok.models),
        _choice(GEMINI, "GM-N1", "Gemini", "Google", gemini.not_ready, gemini.models),
        _server_choice(QWEN, "QW-3N", "Qwen", "Alibaba"),
        _server_choice(DEEPSEEK, "DP-S3k", "DeepSeek", "DeepSeek"),
        _splice(),
    ))
CREW = Parameter(
    "crew", f"Models that aren't the usual ones, such as coder={_OPUS}:high")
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


def _team_of(models: str) -> Crew:
    """The AI's usual team. The Droid setup says which model Qwen and DeepSeek use."""
    team = CREWS[models]
    if models not in opencode.DROIDS:
        return team
    try:
        model = usual(models, read(setup_path()))
    except SetupError:
        return team  # the droid's own check stops the run, and says why
    return Crew(**{one.name: replace(getattr(team, one.name), model=model)
                   for one in fields(team)})


def crew(models: str, changes: str = "") -> Crew:
    """The AI's usual team, with the changes that Plan's `crew` parameter makes. For Splice
    each change can name an AI too, as in coder=Codex/gpt-6.2-sol:high."""
    if models not in CREWS:
        raise PreIssuanceFailure(
            f"start a new run with --models {' or '.join(CREWS)}, not {models or 'nothing'}")
    changed: dict[str, Role] = {}
    for change in filter(None, map(str.strip, changes.split(","))):
        name, _, wanted = (part.strip() for part in change.partition("="))
        if name not in _JOBS:
            raise PreIssuanceFailure(
                f"crew: there is no role called {name!r}: pick {', '.join(_JOBS)}")
        place = _place(name)
        if place in changed:
            raise PreIssuanceFailure(f"crew: {name} is there twice")
        ai = models
        if models == SPLICE and "/" in wanted:
            ai, _, wanted = wanted.partition("/")
            if ai == SPLICE or ai not in CREWS:
                raise PreIssuanceFailure(
                    f"crew: {name}: there is no AI called {ai!r}: pick "
                    f"{', '.join(one for one in CREWS if one != SPLICE)}")
        elif wanted.partition("/")[0] in CREWS:
            raise PreIssuanceFailure(
                f"crew: {name}: only {SPLICE} takes an AI in front of a model")
        changed[place] = _with_model(getattr(CREWS[ai], place), name, wanted)
    return replace(_team_of(models), **changed)


def _with_model(role: Role, name: str, wanted: str) -> Role:
    """This role with a model written as `model` or `model:effort`."""
    # Claude Code says nothing of an effort it doesn't have. It uses its default.
    efforts = CLAUDE_EFFORTS if role.models == CLAUDE_CODE else EFFORTS
    model, _, effort = wanted.rpartition(":")
    if not model or (effort and not effort.isalpha()):  # a name can have a colon, as in v1:0
        model, effort = wanted, ""
    elif effort not in efforts:
        raise PreIssuanceFailure(
            f"crew: {name}: {effort!r} isn't an effort: pick {', '.join(efforts)}")
    if not _MODEL_NAME.fullmatch(model):
        raise PreIssuanceFailure(f"crew: {name}: {model!r} isn't the name of a model")
    if role.models == CLAUDE_CODE and "claude-" not in model:
        raise PreIssuanceFailure(
            f"crew: {name}: give the full name of a Claude model, such as {_OPUS}, not {model}")
    if role.models == GEMINI:  # its names end with the effort
        start, _, ending = model.rpartition("-")
        if start and ending in EFFORTS:
            model, effort = start, effort or ending
        effort = effort or role.effort
        model = f"{model}-{effort}"
    return replace(role, model=model, effort=effort or role.effort)


def terms(run_id: str, repo: str, branch: str, models: str = CLAUDE_CODE,
          changes: str = "") -> dict[str, Any]:
    """The part of a contract the Planner has no say in: the team and its limits,
    and the project's repo and branch."""
    team = crew(models, changes)
    minutes, dollars, more_dollars = _most_it_could_use(team)
    # Each limit is there if someone in the crew can be held to it.
    cost: dict[str, float] = {}
    if dollars:
        cost |= {"dollars": DOLLARS, "most_dollars": dollars, "more_dollars": more_dollars}
    if not all(role.dollars for role in team.team):
        cost["tokens"] = TOKENS
    return {
        "models": models,
        "team": [
            {"role": role.speaker.value, "model": role.model, "effort": role.effort,
             "tools": list(role.tools), "minutes": role.minutes, "dollars": role.dollars,
             **({"models": role.models} if models == SPLICE else {})}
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
                member["minutes"], member["dollars"], _ai_of(member, contract))


def team_by_ai(contract: Mapping[str, Any]) -> dict[str, list[Mapping[str, Any]]]:
    """The members of the contract's team that each AI does the work of."""
    found: dict[str, list[Mapping[str, Any]]] = {}
    for member in contract["team"]:
        found.setdefault(_ai_of(member, contract), []).append(member)
    return found


def _ai_of(member: Mapping[str, Any], contract: Mapping[str, Any]) -> str:
    ai: str = member.get("models") or contract.get("models") or CLAUDE_CODE
    return ai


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
