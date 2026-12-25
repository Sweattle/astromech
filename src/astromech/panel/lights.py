"""Which stages the panel has a light for.

Most stages have one of their own. Stages that do the same job again, such as a
second try, can share one: it shows the latest that has begun.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def lights(stages: Sequence[Mapping[str, Any]],
           asking: str | None = None) -> list[Mapping[str, Any]]:
    """One stage for each light, in order. `id` is still the stage's own. `asking` is
    the stage that waits for an approval, which its light shows before it begins."""
    now = next((stage["light_says"] for stage in reversed(stages)
                if stage.get("light_says") and _begun(stage)), None)
    shared: dict[str, list[Mapping[str, Any]]] = {}
    for stage in stages:
        shared.setdefault(stage.get("light") or f"only {stage['id']}", []).append(stage)
    return [_shown(group, now, asking) for group in shared.values()]


def _shown(group: Sequence[Mapping[str, Any]], now: str | None,
           asking: str | None) -> Mapping[str, Any]:
    # Once the next round has begun, every light starts again with it.
    group_now = [one for one in group if one.get("light_says") == now] or group
    stage = (next((one for one in group if one["id"] == asking), None)
             or next((one for one in reversed(group_now) if _begun(one)), None)
             or next((one for one in group_now if not one.get("idle")), group_now[0]))
    if not stage.get("past") and not stage.get("gated"):
        # A later try has often never been needed before.
        past: list[float] = next((one["past"] for one in group if one.get("past")), [])
        return {**stage, "past": past}
    return stage


def _begun(stage: Mapping[str, Any]) -> bool:
    return stage.get("state", "not-started") != "not-started" and not stage.get("idle")
