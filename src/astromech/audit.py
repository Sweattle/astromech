"""Audit-record construction and the audit-sink contract for operations.

`AuditEmitter` builds immutable `AuditRecord`s and appends them to an `AuditSink`
that assigns the authoritative monotonic per-run sequence number. Stores keep
each record as canonical JSON plus a SHA-256 hash chain (`chain_hash`), so
`verify_chain` can show a record that was changed, removed or reordered after
it was written. The durable stores are ``tablestore.AzureTableAuditSink`` and
``blobaudit.AppendBlobAuditSink`` (write-once, under an immutability policy);
`JsonLinesAuditSink` is a local-file option. All three are `ChainedAuditSink`s:
the chaining and retry live here once, and each store adds only storage. `detect_gaps` spots absent
sequence numbers. See
``docs/core-spine-components.md`` for the overview and ``docs/api-reference.md``
for the full reference.
"""

from __future__ import annotations

import hashlib
import json
import os
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .clock import Clock
from .models import Reversibility, Stage


@dataclass(frozen=True)
class AuditRecord:
    """An immutable audit entry describing one action.

    Captures who/what authorised and executed the action, the before/after state,
    supporting evidence, and links back to the ledger. `sequence` is assigned by
    the sink on append (0 until appended). `stage` is None for run-level events
    (run started / finished).
    """

    runbook_id: str
    run_id: str
    stage: Stage | None
    action: str
    request_claims: str
    human_identity: str
    workload_identity: str
    approval_ref: str
    fencing_token: int
    before_state: str | None
    after_state: str | None
    rpo_snapshot: str | None
    artifact_digests: tuple[str, ...]
    native_exit_codes: tuple[int, ...]
    ledger_ref: str
    emitted_at: datetime
    sequence: int = 0  # stamped by the sink; 0 until appended


class AuditSink(Protocol):
    """`append` assigns + returns the authoritative monotonic sequence per
    ``(runbook_id, run_id)``
    (gap-detectable via `detect_gaps` — a real server-side monotonic key can
    skip values, so callers must not assume contiguity). A real WORM sink
    realizes this server-side (append API / monotonic key), so the
    client never computes the sequence."""

    def append(self, record: AuditRecord) -> int:
        """Persist `record` and return its authoritative monotonic sequence."""
        ...


class AuditEmitter:
    """Builds audit records and appends them to an `AuditSink`.

    The sink assigns the authoritative sequence number; the emitter stamps the
    emission time from the injected `Clock` and never computes the sequence
    itself.
    """

    def __init__(self, sink: AuditSink, clock: Clock) -> None:
        self._sink = sink
        self._clock = clock

    def emit(
        self,
        *,
        runbook_id: str,
        run_id: str,
        stage: Stage | None,
        action: str,
        request_claims: str,
        human_identity: str,
        workload_identity: str,
        approval_ref: str,
        fencing_token: int,
        before_state: str | None,
        after_state: str | None,
        rpo_snapshot: str | None,
        artifact_digests: tuple[str, ...],
        native_exit_codes: tuple[int, ...],
        ledger_ref: str,
    ) -> AuditRecord:
        """Build an audit record, append it, and return it with its sequence.

        All fields are recorded verbatim; the emission time is stamped from the
        clock and the sequence number is assigned by the sink.

        Args:
            runbook_id: The runbook the action belongs to.
            run_id: Identifier of the overall run.
            stage: The stage the action belongs to, or None for a run-level event.
            action: What was done (verb phrase).
            request_claims: Claims from the request that triggered the action.
            human_identity: The human on whose authority the action ran.
            workload_identity: The workload/managed identity that executed it.
            approval_ref: Reference to the upstream approval-service decision.
            fencing_token: The lease token under which the action ran.
            before_state: State observed before the action, if any.
            after_state: State observed after the action, if any.
            rpo_snapshot: RPO evidence reference, if any.
            artifact_digests: Digests of artifacts involved.
            native_exit_codes: Exit codes from any native tools invoked.
            ledger_ref: Reference to the corresponding ledger record.

        Returns:
            The appended `AuditRecord`, with `sequence` set by the sink.
        """
        record = AuditRecord(
            runbook_id=runbook_id,
            run_id=run_id,
            stage=stage,
            action=action,
            request_claims=request_claims,
            human_identity=human_identity,
            workload_identity=workload_identity,
            approval_ref=approval_ref,
            fencing_token=fencing_token,
            before_state=before_state,
            after_state=after_state,
            rpo_snapshot=rpo_snapshot,
            artifact_digests=artifact_digests,
            native_exit_codes=native_exit_codes,
            ledger_ref=ledger_ref,
            emitted_at=self._clock.now(),
        )
        sequence = self._sink.append(record)
        return replace(record, sequence=sequence)


# --------------------------------------------------------------------------- #
# Stored form and the hash chain
# --------------------------------------------------------------------------- #

GENESIS_HASH = "0" * 64
"""The ``prev_hash`` of the first record in a run's trail."""


class AuditWriteError(Exception):
    """An audit record could not be appended (after bounded retries)."""


def audit_payload(record: AuditRecord) -> dict[str, Any]:
    """The record as plain JSON types: the exact content that is hashed and kept.

    The stage's declared policy is kept with it, so a record read back later
    still says whether its stage was irreversible.
    """
    row = asdict(record)
    row["stage"] = record.stage.value if record.stage is not None else None
    row["stage_reversibility"] = (
        record.stage.reversibility.value if record.stage is not None else None
    )
    row["stage_gated"] = record.stage.gated if record.stage is not None else None
    row["emitted_at"] = record.emitted_at.isoformat()
    row["artifact_digests"] = list(record.artifact_digests)
    row["native_exit_codes"] = list(record.native_exit_codes)
    return row


def record_from_payload(payload: Mapping[str, Any]) -> AuditRecord:
    """Inverse of `audit_payload`. Raises ``KeyError``/``ValueError``/``TypeError``
    on a malformed payload."""
    stage: Stage | None = None
    if payload.get("stage") is not None:
        reversibility = payload.get("stage_reversibility")
        stage = Stage(
            str(payload["stage"]),
            Reversibility(str(reversibility)) if reversibility is not None
            else Reversibility.REVERSIBLE,
            bool(payload.get("stage_gated", False)),
        )
    return AuditRecord(
        runbook_id=str(payload["runbook_id"]),
        run_id=str(payload["run_id"]),
        stage=stage,
        action=str(payload["action"]),
        request_claims=str(payload["request_claims"]),
        human_identity=str(payload["human_identity"]),
        workload_identity=str(payload["workload_identity"]),
        approval_ref=str(payload["approval_ref"]),
        fencing_token=int(payload["fencing_token"]),
        before_state=_opt(payload.get("before_state")),
        after_state=_opt(payload.get("after_state")),
        rpo_snapshot=_opt(payload.get("rpo_snapshot")),
        artifact_digests=tuple(str(d) for d in payload["artifact_digests"]),
        native_exit_codes=tuple(int(c) for c in payload["native_exit_codes"]),
        ledger_ref=str(payload["ledger_ref"]),
        emitted_at=datetime.fromisoformat(str(payload["emitted_at"])),
        sequence=int(payload["sequence"]),
    )


def _opt(value: object) -> str | None:
    return None if value is None else str(value)


def canonical_json(payload: Mapping[str, Any]) -> str:
    """One fixed text form of a payload (sorted keys, no spaces), so the same
    content always hashes the same."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def chain_hash(payload: Mapping[str, Any], prev_hash: str) -> str:
    """SHA-256 over the previous record's hash and this record's canonical JSON.

    Each record names the hash of the one before it, so changing, removing or
    reordering a record breaks every link after it.
    """
    body = prev_hash + "\n" + canonical_json(payload)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StoredAuditRecord:
    """An audit record as read back from a store, with its chain links."""

    payload: Mapping[str, Any]
    prev_hash: str
    record_hash: str

    @property
    def sequence(self) -> int:
        return int(self.payload.get("sequence", 0))

    @property
    def record(self) -> AuditRecord:
        return record_from_payload(self.payload)


class AuditReader(Protocol):
    """A store that can hand back one run's audit trail, oldest first."""

    def read_run(self, runbook_id: str, run_id: str) -> list[StoredAuditRecord]:
        """Every stored record for ``(runbook_id, run_id)``, ordered by sequence."""
        ...


@dataclass(frozen=True)
class ChainReport:
    """What `verify_chain` found. `ok` means no gaps and no problems."""

    count: int
    first_sequence: int | None
    last_sequence: int | None
    head_hash: str | None
    gaps: tuple[int, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.gaps and not self.problems


def verify_chain(
    rows: Sequence[StoredAuditRecord], *, runbook_id: str, run_id: str
) -> ChainReport:
    """Check one run's audit trail: every hash recomputes, every record links to
    the one before it, sequences have no gaps and start at 1, and every record
    belongs to this run.

    What it cannot see: records cut off the END of the trail (the remaining
    chain is still valid), or a whole trail rewritten by someone with write
    access who recomputes every hash. Compare `head_hash` with a copy kept
    elsewhere (for example the pipeline log) to catch those.
    """
    problems: list[str] = []
    ordered = sorted(rows, key=lambda r: r.sequence)
    if not ordered:
        return ChainReport(0, None, None, None)
    sequences = [r.sequence for r in ordered]
    seen: set[int] = set()
    for seq in sequences:
        if seq in seen:
            problems.append(f"sequence {seq} appears more than once")
        seen.add(seq)
    if sequences[0] != 1:
        problems.append(
            f"the trail starts at {sequences[0]}, not 1: earlier records are missing"
        )
    previous: StoredAuditRecord | None = None
    for row in ordered:
        seq = row.sequence
        try:
            rec = row.record
        except (KeyError, ValueError, TypeError) as exc:
            problems.append(f"record {seq} cannot be read: {exc}")
            rec = None
        if rec is not None and (rec.runbook_id, rec.run_id) != (runbook_id, run_id):
            problems.append(f"record {seq} belongs to {rec.runbook_id}/{rec.run_id}")
        if not row.record_hash:
            problems.append(f"record {seq} has no hash (written before hash chaining)")
        elif chain_hash(row.payload, row.prev_hash) != row.record_hash:
            problems.append(f"record {seq} was changed after it was written")
        if seq == 1 and row.prev_hash != GENESIS_HASH and row.record_hash:
            problems.append("record 1 does not start the chain")
        if previous is not None and previous.sequence + 1 == seq:
            if row.prev_hash != previous.record_hash:
                problems.append(
                    f"record {seq} does not follow record {previous.sequence}"
                )
        previous = row
    return ChainReport(
        count=len(ordered),
        first_sequence=sequences[0],
        last_sequence=sequences[-1],
        head_hash=ordered[-1].record_hash or None,
        gaps=tuple(detect_gaps(sequences)),
        problems=tuple(dict.fromkeys(problems)),
    )


def parse_audit_lines(text: str) -> list[StoredAuditRecord]:
    """Parse JSON lines written as `ChainedEntry.line`, oldest first by sequence.

    A line that is not a JSON object is kept as an unreadable record (sequence
    0), so `verify_chain` reports it instead of the read failing.
    """
    rows: list[StoredAuditRecord] = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            raw = None
        if not isinstance(raw, dict):
            rows.append(StoredAuditRecord({"unreadable_line": number}, "", ""))
            continue
        prev_hash = str(raw.pop("prev_hash", ""))
        record_hash = str(raw.pop("hash", ""))
        rows.append(StoredAuditRecord(raw, prev_hash, record_hash))
    return sorted(rows, key=lambda r: r.sequence)


# --------------------------------------------------------------------------- #
# The one chained-append algorithm every store shares
# --------------------------------------------------------------------------- #


class AuditAppendConflict(Exception):
    """Another writer appended to the trail first; re-read the head and retry."""


@dataclass(frozen=True)
class ChainHead:
    """The end of one run's trail: the last sequence, its hash, and a
    store-specific write position (the blob's length; 0 where unused)."""

    sequence: int = 0
    record_hash: str = GENESIS_HASH
    position: int = 0


@dataclass(frozen=True)
class ChainedEntry:
    """One record ready to store: its payload (with `sequence` set) and links."""

    record: AuditRecord
    sequence: int
    payload: Mapping[str, Any]
    prev_hash: str
    record_hash: str

    @property
    def line(self) -> str:
        """The stored JSON-lines form, ending in a newline."""
        row = dict(self.payload, prev_hash=self.prev_hash, hash=self.record_hash)
        return json.dumps(row, sort_keys=True) + "\n"


def head_of(rows: Sequence[StoredAuditRecord], position: int = 0) -> ChainHead:
    """The head of a trail read back oldest first (GENESIS when empty)."""
    if not rows:
        return ChainHead(position=position)
    last = rows[-1]
    return ChainHead(last.sequence, last.record_hash or GENESIS_HASH, position)


class ChainedAuditSink(ABC):
    """The hash-chained `AuditSink` (and `AuditReader`) every store builds on.

    This class owns the whole algorithm: the per-run head cache, the next
    sequence, the hash link to the record before, and the bounded retry when
    another writer gets there first. A store supplies only storage:

    - `read_run`: one run's stored records, oldest first;
    - `_try_write`: store one `ChainedEntry` at the given head, returning the
      new write position, or raise `AuditAppendConflict` if the head moved;
    - `_read_head` (optional): override when the store needs more than the
      last record, as the append blob does for its length.
    """

    def __init__(self, *, max_attempts: int = 5) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._max_attempts = max_attempts
        self._heads: dict[tuple[str, str], ChainHead] = {}

    @abstractmethod
    def read_run(self, runbook_id: str, run_id: str) -> list[StoredAuditRecord]:
        """Every stored record for ``(runbook_id, run_id)``, ordered by sequence."""

    @abstractmethod
    def _try_write(self, entry: ChainedEntry, head: ChainHead) -> int:
        """Store `entry` right after `head`; return the new write position.

        Raises:
            AuditAppendConflict: Another writer appended first.
        """

    def _read_head(self, runbook_id: str, run_id: str) -> ChainHead:
        return head_of(self.read_run(runbook_id, run_id))

    def append(self, record: AuditRecord) -> int:
        key = (record.runbook_id, record.run_id)
        for _attempt in range(self._max_attempts):
            head = self._heads.get(key)
            if head is None:
                head = self._read_head(*key)
            sequence = head.sequence + 1
            payload = audit_payload(replace(record, sequence=sequence))
            entry = ChainedEntry(
                record, sequence, payload, head.record_hash,
                chain_hash(payload, head.record_hash),
            )
            try:
                position = self._try_write(entry, head)
            except AuditAppendConflict:
                self._heads.pop(key, None)  # someone else appended: re-read
                continue
            self._heads[key] = ChainHead(sequence, entry.record_hash, position)
            return sequence
        raise AuditWriteError(
            f"could not append to the audit trail of {record.runbook_id}/"
            f"{record.run_id} after {self._max_attempts} attempts (other writers "
            "kept appending first)"
        )


# --------------------------------------------------------------------------- #
# A local-file sink (the optional, non-durable one)
# --------------------------------------------------------------------------- #


class JsonLinesAuditSink(ChainedAuditSink):
    """An `AuditSink` that appends one JSON object per line to a local file.

    The optional sink (``--audit-store file``). It is NOT durable: a fresh
    agent starts a fresh file, and anyone with the file can edit it. Records
    are hash-chained like the other stores', so `verify_chain` shows edits
    made after the fact; it cannot stop them. Prefer `AppendBlobAuditSink` or
    `AzureTableAuditSink`.

    The sequence for each ``(runbook_id, run_id)`` continues from the highest
    one already in the file, so appending to an existing file never repeats one.
    """

    def __init__(self, path: str) -> None:
        super().__init__(max_attempts=1)
        self._path = path

    @property
    def path(self) -> str:
        return self._path

    def _rows(self) -> list[StoredAuditRecord]:
        if not os.path.exists(self._path):
            return []
        with open(self._path, encoding="utf-8") as handle:
            return parse_audit_lines(handle.read())

    def _try_write(self, entry: ChainedEntry, head: ChainHead) -> int:
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "a", encoding="utf-8") as handle:
            handle.write(entry.line)
        return 0

    def read_run(self, runbook_id: str, run_id: str) -> list[StoredAuditRecord]:
        rows = [
            r for r in self._rows()
            if (r.payload.get("runbook_id"), r.payload.get("run_id"))
            == (runbook_id, run_id)
        ]
        return sorted(rows, key=lambda r: r.sequence)


def detect_gaps(sequences: list[int]) -> list[int]:
    """Return the missing sequence numbers between min and max (inclusive).

    A real server-side monotonic key may legitimately skip values, so an empty
    result means "no gaps within the observed range" — not "starts at 1".

    Args:
        sequences: Observed sequence numbers (unordered, may contain duplicates).

    Returns:
        The sorted list of numbers absent between the min and max observed, or an
        empty list when `sequences` is empty or fully contiguous.
    """
    if not sequences:
        return []
    present = set(sequences)
    return [n for n in range(min(sequences), max(sequences) + 1) if n not in present]
