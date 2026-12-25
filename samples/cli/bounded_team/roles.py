"""The team, the limits it works under, and what it may publish.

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

# How many times the job may be tried before the run gives up.
ATTEMPTS = 3
# How many times, over a whole run, to ask again after an answer that can't be used.
RETRIES = 2

# The branch work starts from, and the one its pull request goes into.
WORK_BRANCH = "develop"

# How the work is tested: what to give Python, once for each check.
CHECKS = (("-m", "pytest", "-q"), ("-m", "mypy"))
# How long all the checks together may take, each time they are run.
CHECK_MINUTES = 15.0


def terms(run_id: str) -> dict[str, Any]:
    """The part of a contract that is the same whatever the job is."""
    minutes, dollars = _most_it_could_use()
    return {
        "team": [
            {"role": role.speaker.value, "model": role.model, "effort": role.effort,
             "tools": list(role.tools), "minutes": role.minutes, "dollars": role.dollars}
            for role in TEAM
        ],
        "checks": [list(check) for check in CHECKS],
        "limits": {"attempts": ATTEMPTS, "retries": RETRIES,
                   "check_minutes": CHECK_MINUTES,
                   "most_minutes": minutes, "most_dollars": dollars},
        "publish": {"branch": f"bounded-team/{run_id}", "into": WORK_BRANCH},
    }


def approved_role(contract: Mapping[str, Any], speaker: Speaker) -> Role:
    """This team member, with the model and limits the owner approved."""
    member = next(m for m in contract["team"] if m["role"] == speaker.value)
    return Role(speaker, member["model"], member["effort"], tuple(member["tools"]),
                member["minutes"], member["dollars"])


def _most_it_could_use() -> tuple[float, float]:
    """The longest (in minutes) and dearest (in dollars) the team could be.

    Every attempt is used, and every retry goes to the slowest and dearest role.
    The Release Manager is asked twice: for its checklist, then for its verdict.
    The checks run before the first attempt, in each attempt, and before release.
    """
    def total(amounts: dict[Speaker, float]) -> float:
        release = amounts[Speaker.RELEASE_MANAGER]
        one_attempt = sum(amounts.values()) - release
        return ATTEMPTS * one_attempt + RETRIES * max(amounts.values()) + 2 * release

    checks = (1 + ATTEMPTS + 1) * CHECK_MINUTES
    return (total({role.speaker: role.minutes for role in TEAM}) + checks,
            total({role.speaker: role.dollars for role in TEAM}))
