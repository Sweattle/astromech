"""The team and the limits it works under. Nothing here is about one project.

These are the starting choices. They are copied into every contract, so the
owner approves them with the job, and the later runbooks use the contract's
copy. Changing this file never changes a contract that already exists.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .agent import Role
from .runlog import Speaker

_OPUS = "claude-opus-5-6"
_SONNET = "claude-sonnet-5-6"
_READ = ("Read", "Grep", "Glob")

PLANNER = Role(Speaker.PLANNER, _OPUS, "high", _READ, minutes=15, dollars=3)
# A different model from its reviewers, so they are less likely to share a blind spot.
CODER = Role(Speaker.CODER, _SONNET, "medium", (*_READ, "Edit", "Write"),
             minutes=30, dollars=5)
ENFORCER = Role(Speaker.ENFORCER, _OPUS, "high", _READ, minutes=15, dollars=3)
CODE_REVIEWER = Role(Speaker.CODE_REVIEWER, _OPUS, "high", _READ, minutes=15, dollars=3)
RELEASE_MANAGER = Role(Speaker.RELEASE_MANAGER, _OPUS, "high", _READ,
                       minutes=15, dollars=3)

# Who works once the contract is approved.
TEAM = (CODER, ENFORCER, CODE_REVIEWER, RELEASE_MANAGER)

# A reviewer's first look is free. After that, every look that isn't clean is a strike,
# for an old problem or a new one. All the judges share one count, so Build always ends.
STRIKES = 3
# It also asks once a round has spent this much, at list price. What has begun is finished.
DOLLARS = 15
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


def terms(run_id: str, repo: str, branch: str) -> dict[str, Any]:
    """The part of a contract the Planner has no say in: the team and its limits,
    and the project's repo and branch."""
    minutes, dollars, more_dollars = _most_it_could_use()
    return {
        "team": [
            {"role": role.speaker.value, "model": role.model, "effort": role.effort,
             "tools": list(role.tools), "minutes": role.minutes, "dollars": role.dollars}
            for role in TEAM
        ],
        "limits": {"strikes": STRIKES, "rounds": ROUNDS, "dollars": DOLLARS,
                   "retries": RETRIES,
                   "most_minutes": minutes, "most_dollars": dollars,
                   "more_dollars": more_dollars},
        "publish": {"repo": repo, "branch": f"bounded-team/{run_id}", "into": branch},
    }


def approved_role(contract: Mapping[str, Any], speaker: Speaker) -> Role:
    """This team member, with the model and limits the owner approved."""
    member = next(m for m in contract["team"] if m["role"] == speaker.value)
    return Role(speaker, member["model"], member["effort"], tuple(member["tools"]),
                member["minutes"], member["dollars"])


def _most_it_could_use() -> tuple[float, float, float]:
    """The longest (in minutes) and dearest (in dollars) the team could be without
    asking, and the dollars that a yes to Round 2 could add.

    Every retry goes to the slowest and dearest role. The Release Manager is asked
    twice: for its checklist, then for its verdict.
    """
    def dearest(goes: int) -> float:
        # The last go may begin just before the dollars run out.
        return min(goes * one_go, DOLLARS + one_go)

    builders = [role for role in TEAM if role.speaker is not Speaker.RELEASE_MANAGER]
    one_go = sum(role.dollars for role in builders)
    minutes = (GOES[0] * sum(role.minutes for role in builders)
               + RETRIES * max(role.minutes for role in TEAM) + 2 * RELEASE_MANAGER.minutes)
    dollars = (dearest(GOES[0])
               + RETRIES * max(role.dollars for role in TEAM) + 2 * RELEASE_MANAGER.dollars)
    return minutes, dollars, dearest(GOES[1])
