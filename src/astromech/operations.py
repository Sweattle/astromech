"""Execution layer for operations — the irreversible-op contract.

Sits above the reversibility-agnostic `OperationLedger`. `run_operation` reconciles toward a declared desired state, invokes an irreversible
operation at most once, and persists the Azure long-running-operation (LRO)
continuation token to the ledger so a crashed worker RE-ATTACHES to the in-flight
operation instead of re-issuing it.

The LRO is a narrow `Protocol` seam: the real adapter wraps an ``azure-mgmt``
``LROPoller`` (supplied by the caller); tests inject in-memory fakes. No live Azure here.
"""

from __future__ import annotations

import logging
from typing import Callable, Protocol

from .ledger import LedgerRecord, OperationLedger, PostConditionError, ReplayError
from .models import OperationState

_log = logging.getLogger(__name__)

# Backstop cap for reload-and-redispatch on lost CAS races. A single
# reload recovers the common case; the cap prevents unbounded spinning under
# pathological contention. Exhausting it leaves the record IN_PROGRESS (surfaced
# INDETERMINATE upstream) — never a blind duplicate begin().
_MAX_REDISPATCH = 3


class LongRunningOperation(Protocol):
    """The part of an ``azure-mgmt`` ``LROPoller`` this layer needs."""

    def done(self) -> bool:
        """True once the operation has reached a terminal state."""
        ...

    def status(self) -> str:
        """Provider status string (e.g. 'Succeeded', 'Failed')."""
        ...

    def result(self) -> object:
        """Block until terminal; raise on failure. Returns the operation result."""
        ...

    def continuation_token(self) -> str:
        """An opaque, persistable handle to re-attach to this operation."""
        ...


class PollerFactory(Protocol):
    """Rehydrates a poller from a persisted continuation token."""

    def resume(self, continuation_token: str) -> LongRunningOperation:
        """Re-attach to an in-flight operation (SDK ``from_continuation_token``)."""
        ...


class PollerTimeout(Exception):
    """A LOCAL timeout while awaiting the LRO (the operation may still be running).
    Not a provider failure: keep the record IN_PROGRESS + persisted token so a resume
    re-attaches. The concrete adapter raises this from `result()` on its own deadline."""


class ProviderTerminalFailure(Exception):
    """A provider-CONFIRMED terminal rejection of the operation. The only post-issuance
    signal that maps to FAILED. The concrete adapter raises this after classifying a
    real Azure terminal-failure response."""


class PreIssuanceFailure(Exception):
    """The provider rejected the request BEFORE the operation was issued — a throttling
    429, an auth rejection, a validation error. Provably nothing was started, so a
    re-attempt cannot duplicate an irreversible mutation: this is the ONE failure class
    that is safe to retry automatically, and the only thing `AccountOutcome.retryable`
    was ever meant to mean.

    The concrete adapter raises this after classifying the response. An UNCLASSIFIED
    exception must NEVER be widened into this: an ambiguous failure (a socket timeout
    that may have been accepted server-side) has to keep the record torn and resumable
    for an operator, because re-issuing it could apply the mutation twice.
    """


def run_operation(
    ledger: OperationLedger,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    poller_factory: PollerFactory,
) -> LedgerRecord:
    """Execute one operation under the irreversible-op contract.

    - Reconcile-toward-desired: if already at `desired_state`, complete without
      invoking `begin` (declarative, never blind-toggle).
    - One-shot: a fresh operation invokes `begin` once, persists the LRO token,
      awaits it, verifies the post-condition, and completes/fails.
    - Never re-issue: an IN_PROGRESS op is finalised by re-attaching to its
      persisted token — `begin` is never called twice for an irreversible stage.

    `desired_state=None` declares the operation UNVERIFIABLE: the provider exposes no
    observable that distinguishes "done" from "not done" (for example, a
    "force" action whose guard only runs when the target is already in the end state,
    so a successful run moves nothing a reader can see). Such an
    operation still gets the full ledger: recorded intent, a persisted LRO token, and
    at-most-once issuance under a fence. What it does NOT get is reconcile-toward-desired
    or post-condition verification — there is nothing to reconcile against, so the LRO's
    own verdict is the only evidence, and `observe()` is recorded for the audit trail
    without being asserted on. Callers must pair this with an intent whose
    `expected_post_condition` is None, or the pre-invoke guard fails the op closed.

    Idempotent under replay: a COMPLETED/FAILED record is returned unchanged.

    Contention-safe: the state dispatch runs inside a bounded reload loop. Losing a
    CAS race (a concurrent worker advanced the record) surfaces as `ReplayError`; we
    reload the now-current record and redispatch by its new state. A lost `begin`
    race lands the reload in the IN_PROGRESS branch (resume, no new `begin`). If the
    cap is exhausted we return the latest snapshot (IN_PROGRESS -> INDETERMINATE
    upstream) rather than re-issuing an irreversible operation.
    """
    for _attempt in range(_MAX_REDISPATCH):
        stored = ledger.get(record) or record
        try:
            return _dispatch(
                ledger, stored, record,
                fencing_token=fencing_token,
                desired_state=desired_state,
                observe=observe,
                begin=begin,
                poller_factory=poller_factory,
            )
        except ReplayError:
            continue  # lost a race; reload and redispatch by the now-current state
    return ledger.get(record) or record


def _dispatch(
    ledger: OperationLedger,
    stored: LedgerRecord,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    poller_factory: PollerFactory,
) -> LedgerRecord:
    """Single state-dispatch pass over `stored` (the freshly-read record). May raise
    `ReplayError` from any ledger CAS; `run_operation`'s loop reloads and retries."""
    if stored.state in (OperationState.COMPLETED, OperationState.FAILED):
        return stored

    if stored.state is OperationState.IN_PROGRESS:
        adopted = ledger.resume(
            stored.runbook_id, stored.run_id, stored.stage, stored.resource_id,
            fencing_token=fencing_token,
        )
        if adopted is None:
            return ledger.get(record) or stored
        return _resume(
            ledger, adopted,
            fencing_token=fencing_token,
            desired_state=desired_state,
            observe=observe,
            begin=begin,
            poller_factory=poller_factory,
        )

    # INTENDED: a strictly-greater lease first adopts the record so begin()'s exact-
    # token check passes. A crash after record_intent but before begin() otherwise
    # strands the record under the old token, and the higher-fence takeover would
    # FenceError at begin(). Equal token / non-INTENDED record -> no-op.
    rebound = ledger.rebind_intent(
        stored.runbook_id,
        stored.run_id,
        stored.stage,
        stored.resource_id,
        fencing_token=fencing_token,
    )
    if rebound is not None:
        stored = rebound
    # observe, move to IN_PROGRESS, then reconcile or invoke.
    current = observe()
    stored = ledger.begin(stored, fencing_token=fencing_token)
    if desired_state is not None and current == desired_state:
        return _complete_or_fail(
            ledger, stored, current, fencing_token=fencing_token
        )
    # The mirror of the guard below: a verifiable irreversible op (desired_state is
    # not None) MUST carry a recorded objective. A torn or legacy row deserialises a
    # missing property to None (`tablestore._opt_str`), and completing on None skips
    # post-condition verification entirely — so issue nothing and fail closed.
    if (
        stored.stage.irreversible
        and desired_state is not None
        and stored.expected_post_condition is None
    ):
        return ledger.fail(
            stored,
            fencing_token=fencing_token,
            post_condition=(
                "pre-invoke-guard: irreversible record has no recorded "
                f"expected_post_condition for desired {desired_state!r}"
            ),
        )
    if (
        stored.stage.irreversible
        and stored.expected_post_condition is not None
        and stored.expected_post_condition != desired_state
    ):
        return ledger.fail(
            stored,
            fencing_token=fencing_token,
            post_condition=(
                f"pre-invoke-guard: desired {desired_state!r} != "
                f"expected {stored.expected_post_condition!r}"
            ),
        )
    return _invoke(
        ledger, stored, fencing_token=fencing_token, observe=observe, begin=begin
    )


def _invoke(
    ledger: OperationLedger,
    record: LedgerRecord,
    *,
    fencing_token: int,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
) -> LedgerRecord:
    try:
        poller = begin()
    except PreIssuanceFailure as exc:
        # Provably never issued. The record is already IN_PROGRESS with no token (the
        # caller moved it there before this call), which no resume can re-attach to --
        # it would strand the account INDETERMINATE for the life of the run_id.
        # Return it to INTENDED so a retry re-invokes cleanly, then let the exception
        # carry the retryable classification up to the outcome layer.
        ledger.reopen(
            record,
            fencing_token=fencing_token,
            reason=f"pre-issuance failure, operation not issued: {exc}",
        )
        raise
    except Exception as exc:
        # Unclassified: the request may or may not have reached the provider, so
        # the record stays IN_PROGRESS (never FAILED, never re-issued). Store the
        # reason on it before the exception goes up, so status shows why.
        _note_error(
            ledger, record, fencing_token=fencing_token,
            error=f"start of the operation failed, outcome unknown: {_describe(exc)}",
        )
        raise
    record = ledger.record_lro_token(
        record, fencing_token=fencing_token, lro_token=poller.continuation_token()
    )
    return _finalize(
        ledger, record, poller, fencing_token=fencing_token, observe=observe
    )


def _complete_or_fail(
    ledger: OperationLedger,
    record: LedgerRecord,
    observed_post_state: str,
    *,
    fencing_token: int,
) -> LedgerRecord:
    """Complete the operation, or record FAILED if the observed post-state fails
    the recorded post-condition. Never raises `PostConditionError` — an issued or
    reconciled operation is always finalised (COMPLETED or FAILED), never left
    dangling IN_PROGRESS for a resume loop.
    """
    try:
        return ledger.complete(
            record, fencing_token=fencing_token, observed_post_state=observed_post_state
        )
    except PostConditionError as exc:
        return ledger.fail(
            record,
            fencing_token=fencing_token,
            post_condition=f"post-condition-failed: {exc}",
        )


def _finalize(
    ledger: OperationLedger,
    record: LedgerRecord,
    poller: LongRunningOperation,
    *,
    fencing_token: int,
    observe: Callable[[], str],
) -> LedgerRecord:
    try:
        poller.result()
    except ProviderTerminalFailure as exc:
        return ledger.fail(
            record, fencing_token=fencing_token, post_condition=f"lro-failed: {exc}"
        )
    except PollerTimeout as exc:
        # Local timeout: leave IN_PROGRESS (token already persisted) for a resume,
        # but say so on the record.
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=(
                "timed out waiting for the operation; it may still be running "
                f"(re-run to re-attach): {_describe(exc)}"
            ),
        )
    except Exception as exc:
        # Uncertain post-issuance failure: never mark FAILED, never re-issue.
        # Leave IN_PROGRESS (resumable) and record why, so the caller reports
        # "needs a look" with a reason rather than a bare "in progress".
        _log.warning("operation %s: outcome unknown", record.key, exc_info=exc)
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=(
                "waiting for the operation failed, outcome unknown: "
                f"{_describe(exc)}"
            ),
        )
    observed_post = observe()
    return _complete_or_fail(
        ledger, record, observed_post, fencing_token=fencing_token
    )


def _describe(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _note_error(
    ledger: OperationLedger, record: LedgerRecord, *, fencing_token: int, error: str
) -> LedgerRecord:
    """Store `error` on an IN_PROGRESS record and return the updated record.

    Best effort against a concurrent writer (a lost version race returns the
    current record unchanged); a `FenceError` propagates, because it means this
    worker no longer owns the record.
    """
    try:
        return ledger.note_error(record, fencing_token=fencing_token, error=error)
    except ReplayError:
        _log.warning("could not record error on %s: %s", record.key, error)
        return ledger.get(record) or record


def _resume(
    ledger: OperationLedger,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    poller_factory: PollerFactory,
) -> LedgerRecord:
    # Reconcile first: observe the live world BEFORE re-attaching to the persisted token.
    # If the world already reached the objective, finalize without the token -- a completed
    # irreversible op must be reportable even when its LRO handle is stale/unreadable, and a
    # flaky token resume must never mask a done operation. An UNVERIFIABLE op
    # (desired_state=None) has no objective to observe, so it always goes to the token.
    current = observe()
    if desired_state is not None and current == desired_state:
        return _complete_or_fail(
            ledger, record, current, fencing_token=fencing_token
        )

    # Not yet at desired: re-attach to an in-flight operation via its persisted token --
    # never re-issue.
    if record.lro_token is not None:
        poller = poller_factory.resume(record.lro_token)
        return _finalize(
            ledger, record, poller, fencing_token=fencing_token, observe=observe
        )

    # Torn IN_PROGRESS with no token. Irreversible stages MUST NOT be re-invoked: the LRO
    # may still be running with no persisted token to re-attach to; marking FAILED here would
    # falsely condemn an op that may yet complete. Stay IN_PROGRESS (-> INDETERMINATE
    # upstream) for a resume loop / operator to reconcile; never re-issue.
    if record.stage.irreversible:
        if record.last_error is not None:
            return record  # keep the original reason
        return _note_error(
            ledger, record, fencing_token=fencing_token,
            error=(
                "the step was started but no handle to it was saved (the worker "
                "probably stopped mid-step)"
            ),
        )

    # Reversible stage: ordinary retry is safe.
    return _invoke(
        ledger, record, fencing_token=fencing_token, observe=observe, begin=begin
    )
