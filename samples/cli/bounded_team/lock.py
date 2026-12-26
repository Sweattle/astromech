"""The lock-contract stage: keep exactly what the owner approved.

This stage is gated, so Astromech stops here until the owner has read the
contract and approved it. Then this makes the locked copy, which is the only
one the later runbooks accept.

A locked contract is known by its fingerprint. Change one character and the
fingerprint no longer matches, so it is refused.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput

from .contract import as_markdown, write_whole
from .lens_temper import approval_review
from .runlog import Level, Speaker
from .setupcheck import open_log, path_parameter


class LockContract:
    """The stage."""

    def observe(self, ctx: StageContext) -> str:
        contract, locked = _read(_file(ctx, "contract.json")), _read(_file(ctx, "locked.json"))
        return "locked" if locked and locked == contract else "not locked"

    def desired(self, ctx: StageContext) -> str | None:
        return "locked"

    def act(self, ctx: StageContext) -> None:
        log = open_log(ctx)
        try:
            data, fingerprint = _unchanged(ctx)
        except PreIssuanceFailure as error:
            log.write(Speaker.ASTROMECH, str(error), Level.ERROR)
            raise

        ctx.ensure_lease()  # still our run? Then it is safe to write.
        write_whole(_file(ctx, "locked.json"), data)
        log.write(Speaker.ASTROMECH, "You approved the spec")
        ctx.record_output(StageOutput(digests=(fingerprint,), text="contract locked"))


    def for_approval(self, ctx: StageContext) -> str:
        data, fingerprint = _unchanged(ctx)
        contract = as_markdown(json.loads(data), fingerprint, plain=True)
        if ctx.parameters.get("lens-temper", "").strip():
            return approval_review(_file(ctx, "lens-temper.json"), fingerprint) + contract
        return contract


def _unchanged(ctx: StageContext) -> tuple[bytes, str]:
    """The contract and its fingerprint. The owner may read the .md file, and the
    team will work from the .json one, so they must still say the same thing. And it
    must be the one the Planner wrote: the audit trail has its fingerprint, so
    swapping both files is noticed too, before the owner's yes or after it."""
    data = _read(_file(ctx, "contract.json"))
    fingerprint = hashlib.sha256(data).hexdigest()
    if (not data or _read(_file(ctx, "contract.md")) != _readable(data, fingerprint)
            or ctx.recorded("write-contract") != (fingerprint,)):
        raise PreIssuanceFailure(
            "the contract files have changed since the Planner wrote them. Put "
            "them back, or change the job file and start a new run")
    return data, fingerprint


def load_locked(path: Path, fingerprint: str) -> dict[str, Any]:
    """The locked contract, if it is still the one with this fingerprint."""
    data = _read(path)
    if not data:
        raise PreIssuanceFailure(f"there is no locked contract at {path}")
    if hashlib.sha256(data).hexdigest() != fingerprint.strip().lower():
        raise PreIssuanceFailure(f"{path} is not the contract with that fingerprint")
    contract: dict[str, Any] = json.loads(data)
    if "repo" not in contract["publish"]:
        raise PreIssuanceFailure(
            "this contract is from before contracts named their repo: run Plan again")
    return contract


def _file(ctx: StageContext, ending: str) -> Path:
    return path_parameter(ctx.parameters, "state") / f"{ctx.run_id}.{ending}"


def _read(path: Path) -> bytes:
    """What the file holds, or nothing if there is no such file."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def _readable(data: bytes, fingerprint: str) -> bytes:
    """What the .md file should hold for this contract, or nothing if it is broken."""
    try:
        return as_markdown(json.loads(data), fingerprint).encode("utf-8")
    except (ValueError, KeyError, TypeError, AttributeError):
        return b"(not a contract)"
