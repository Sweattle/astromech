"""Azure Table Storage back ends for the lock and ledger seams.

This module supplies the real persistence behind the Protocol seams
(`LockStore`, `LedgerStore`) without changing anything above them. Both stores
map onto exactly two Azure Table primitives, exposed here through the narrow
`TableBackend` seam so the production `TableClient` and an in-memory test double
are interchangeable:

- **Insert Entity** -> `create_entity`; an existing row raises
  ``ResourceExistsError`` (HTTP 409) -> the store returns ``False``. This is how
  "first writer wins" and "operation already recorded" stay atomic.
- **If-Match replace** -> `replace_entity(..., etag=...)`; a stale ETag raises
  ``ResourceModifiedError`` (HTTP 412) -> the store returns ``False``. This is the
  server-side compare-and-set.

`AzureTableAuditSink` is the durable audit store. It only ever inserts (never
replaces or deletes) and hash-chains each run's records; it lives in its own
table. Keys are made Table-legal and collision-free via ``tablekeys``. See
``docs/core-spine-components.md`` and ``docs/api-reference.md``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Protocol

from azure.core import MatchConditions
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.data.tables import TableClient, UpdateMode

from .audit import (
    AuditAppendConflict,
    ChainedAuditSink,
    ChainedEntry,
    ChainHead,
    StoredAuditRecord,
    canonical_json,
)
from .tablekeys import encode_key_segment
from .ledger import LedgerRecord
from .models import OperationState, Reversibility, Stage
from .approvals import Approval
from .runs import RunRecord, RunState, run_key

# Fixed PartitionKey for lock rows; RowKey carries the encoded lock key.
_LOCK_PARTITION = "lock"

# Fixed RowKey for a run record. Its PartitionKey is encode(runbook_id|run_id),
# the same partition as that run's ledger rows; ledger RowKeys always contain
# `|` (stage|resource_id), so they can never collide with this one.
_RUN_ROW = "run"

# Ledger optional fields persisted only when set (Azure Table omits None props).
_LEDGER_STR_OPTIONALS = (
    "observed_pre_state",
    "expected_post_condition",
    "post_condition",
    "artifact_digest",
    "lro_token",
    "last_error",
)
_LEDGER_DT_OPTIONALS = ("created_at", "updated_at")


class TableBackend(Protocol):
    """Narrow conditional-write seam over an Azure Table.

    The production adapter wraps ``azure.data.tables.TableClient``; tests inject
    an in-memory fake. Both raise the same `azure.core.exceptions` types so the
    stores' error handling is identical in either setting.
    """

    def create_entity(self, entity: dict[str, object]) -> None:
        """Insert `entity`. Raise ``ResourceExistsError`` if the row exists."""
        ...

    def get_entity(
        self, partition_key: str, row_key: str
    ) -> tuple[dict[str, object], str]:
        """Return ``(properties, etag)``. Raise ``ResourceNotFoundError`` if absent."""
        ...

    def replace_entity(self, entity: dict[str, object], *, etag: str) -> None:
        """Replace the row only if its current ETag equals `etag`.

        Raise ``ResourceModifiedError`` on ETag mismatch (HTTP 412) or
        ``ResourceNotFoundError`` if the row vanished.
        """
        ...


class AzureDataTablesBackend:
    """Production `TableBackend` over ``azure.data.tables.TableClient``.

    Thin, logic-free translation of the seam onto the real SDK: ``create_entity``
    surfaces ``ResourceExistsError`` (409); ``get_entity`` returns the row plus its
    current ETag (from ``TableEntity.metadata``); ``replace_entity`` issues a full
    REPLACE guarded by ``If-Match`` on that ETag (``MatchConditions.IfNotModified``),
    so a stale ETag surfaces ``ResourceModifiedError`` (412). The caller supplies a
    `TableClient` already bound to the target table and authenticated with a
    managed identity or the Azurite dev endpoint in tests.
    """

    def __init__(self, table_client: TableClient) -> None:
        self._client = table_client

    def create_entity(self, entity: dict[str, object]) -> None:
        self._client.create_entity(entity=entity)

    def get_entity(
        self, partition_key: str, row_key: str
    ) -> tuple[dict[str, object], str]:
        entity = self._client.get_entity(
            partition_key=partition_key, row_key=row_key
        )
        etag = str(entity.metadata["etag"])
        return dict(entity), etag

    def query_partition(self, partition_key: str) -> list[dict[str, object]]:
        entities: Iterable[dict[str, object]] = self._client.query_entities(
            "PartitionKey eq @pk", parameters={"pk": partition_key}
        )
        return [dict(e) for e in entities]

    def replace_entity(self, entity: dict[str, object], *, etag: str) -> None:
        self._client.update_entity(
            entity=entity,
            mode=UpdateMode.REPLACE,
            etag=etag,
            match_condition=MatchConditions.IfNotModified,
        )


def _as_int(value: object) -> int:
    # bool is a subclass of int; reject it so a stored True/False can never be
    # silently read back as 1/0.
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int, got {type(value).__name__}")
    return value


def _as_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected str, got {type(value).__name__}")
    return value


def _as_datetime(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"expected datetime, got {type(value).__name__}")
    return value


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"expected str, got {type(value).__name__}")
    return value


def _opt_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    return _as_datetime(value)


class AzureTableLockStore:
    """`LockStore` backed by an Azure Table.

    One row per lock key (``PartitionKey='lock'``, ``RowKey=encode(key)``) holding
    the current ``(token, expires_at)``. `replace` re-reads the row, verifies the
    caller's snapshot still matches, then commits with an If-Match on the row's
    ETag -- preserving the snapshot-CAS contract (return ``False`` on any
    concurrent modification).
    """

    def __init__(self, backend: TableBackend) -> None:
        self._backend = backend

    def _row_key(self, key: str) -> str:
        return encode_key_segment(key)

    def read(self, key: str) -> tuple[int, datetime] | None:
        try:
            props, _etag = self._backend.get_entity(_LOCK_PARTITION, self._row_key(key))
        except ResourceNotFoundError:
            return None
        return _as_int(props["token"]), _as_datetime(props["expires_at"])

    def insert(self, key: str, token: int, expires_at: datetime) -> bool:
        entity: dict[str, object] = {
            "PartitionKey": _LOCK_PARTITION,
            "RowKey": self._row_key(key),
            "token": token,
            "expires_at": expires_at,
        }
        try:
            self._backend.create_entity(entity)
        except ResourceExistsError:
            return False
        return True

    def replace(
        self,
        key: str,
        token: int,
        expires_at: datetime,
        *,
        expected_token: int,
        expected_expires_at: datetime,
    ) -> bool:
        row_key = self._row_key(key)
        try:
            props, etag = self._backend.get_entity(_LOCK_PARTITION, row_key)
        except ResourceNotFoundError:
            return False
        snapshot = (_as_int(props["token"]), _as_datetime(props["expires_at"]))
        if snapshot != (expected_token, expected_expires_at):
            return False
        entity: dict[str, object] = {
            "PartitionKey": _LOCK_PARTITION,
            "RowKey": row_key,
            "token": token,
            "expires_at": expires_at,
        }
        try:
            self._backend.replace_entity(entity, etag=etag)
        except (ResourceModifiedError, ResourceNotFoundError):
            return False
        return True


class AzureTableLedgerStore:
    """`LedgerStore` backed by an Azure Table.

    One row per operation. The natural key
    ``runbook_id | run_id | stage | resource_id`` is split into
    ``PartitionKey=encode(runbook_id|run_id)`` (so a whole run's operations share a
    partition, and the partition always contains ``|`` so it can never be the
    lock partition) and ``RowKey=encode(stage|resource_id)``. `put_if_absent`
    is an atomic Insert; `update` re-reads, checks the stored version still equals
    `expected_version`, then commits with an If-Match on the row's ETag -- the
    server-side version-CAS. Rejects the legacy GUID-RowKey + delete/re-add
    anti-pattern in favour of deterministic keys + ETag-guarded upserts.
    """

    def __init__(self, backend: TableBackend) -> None:
        self._backend = backend

    @staticmethod
    def _pk_rk(key: str) -> tuple[str, str]:
        # key = runbook_id|run_id|stage|resource_id; none of the first three
        # components can contain `|` (enforced by `ledger_key` and the id regex).
        runbook_id, run_id, rest = key.split("|", 2)
        return (
            encode_key_segment(f"{runbook_id}|{run_id}"),
            encode_key_segment(rest),
        )

    @classmethod
    def _keys_for_record(cls, record: LedgerRecord) -> tuple[str, str]:
        # Derive keys through the canonical `record.key` so `ledger_key()`
        # validation (reserved-`|` rejection) fires on every write path -- there
        # is exactly one place the key format lives.
        return cls._pk_rk(record.key)

    @classmethod
    def _to_entity(cls, record: LedgerRecord) -> dict[str, object]:
        partition_key, row_key = cls._keys_for_record(record)
        entity: dict[str, object] = {
            "PartitionKey": partition_key,
            "RowKey": row_key,
            "runbook_id": record.runbook_id,
            "run_id": record.run_id,
            "stage": record.stage.value,
            # The stage's declared policy travels with the row, so a reloaded
            # record still knows it is irreversible (and never re-issues).
            "stage_reversibility": record.stage.reversibility.value,
            "stage_gated": record.stage.gated,
            "resource_id": record.resource_id,
            "intent": record.intent,
            "fencing_token": record.fencing_token,
            "state": record.state.value,
            "version": record.version,
        }
        for field in (*_LEDGER_STR_OPTIONALS, *_LEDGER_DT_OPTIONALS):
            value = getattr(record, field)
            if value is not None:
                entity[field] = value
        return entity

    @staticmethod
    def _from_props(props: dict[str, object]) -> LedgerRecord:
        return LedgerRecord(
            runbook_id=_as_str(props["runbook_id"]),
            run_id=_as_str(props["run_id"]),
            stage=Stage(
                _as_str(props["stage"]),
                Reversibility(_as_str(props["stage_reversibility"])),
                bool(props["stage_gated"]),
            ),
            resource_id=_as_str(props["resource_id"]),
            intent=_as_str(props["intent"]),
            fencing_token=_as_int(props["fencing_token"]),
            state=OperationState(_as_str(props["state"])),
            version=_as_int(props["version"]),
            observed_pre_state=_opt_str(props.get("observed_pre_state")),
            expected_post_condition=_opt_str(props.get("expected_post_condition")),
            post_condition=_opt_str(props.get("post_condition")),
            artifact_digest=_opt_str(props.get("artifact_digest")),
            created_at=_opt_datetime(props.get("created_at")),
            updated_at=_opt_datetime(props.get("updated_at")),
            lro_token=_opt_str(props.get("lro_token")),
            last_error=_opt_str(props.get("last_error")),
        )

    def get(self, key: str) -> LedgerRecord | None:
        partition_key, row_key = self._pk_rk(key)
        try:
            props, _etag = self._backend.get_entity(partition_key, row_key)
        except ResourceNotFoundError:
            return None
        return self._from_props(props)

    def put_if_absent(self, record: LedgerRecord) -> bool:
        try:
            self._backend.create_entity(self._to_entity(record))
        except ResourceExistsError:
            return False
        return True

    def update(self, record: LedgerRecord, *, expected_version: int) -> bool:
        partition_key, row_key = self._keys_for_record(record)
        try:
            props, etag = self._backend.get_entity(partition_key, row_key)
        except ResourceNotFoundError:
            return False
        if _as_int(props["version"]) != expected_version:
            return False
        try:
            self._backend.replace_entity(self._to_entity(record), etag=etag)
        except (ResourceModifiedError, ResourceNotFoundError):
            return False
        return True


def _str_map(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise TypeError("expected a JSON object")
    return {_as_str(k): _as_str(v) for k, v in raw.items()}


class AzureTableRunStore:
    """`RunStore` backed by an Azure Table.

    One row per run: ``PartitionKey=encode(runbook_id|run_id)``, ``RowKey='run'``.
    Parameters and the pinned runbook sources are stored as JSON strings
    (approvals live in their own table, see
    `AzureTableApprovalStore`; an ``approvals`` column left by an older version
    is ignored). `update` is the same
    re-read + version check + If-Match replace as the ledger store. It can share
    a table with the ledger and lock stores without key collisions.
    """

    def __init__(self, backend: TableBackend) -> None:
        self._backend = backend

    @staticmethod
    def _partition(key: str) -> str:
        if key.count("|") != 1:
            raise ValueError(f"run key must be runbook_id|run_id: {key!r}")
        return encode_key_segment(key)

    @classmethod
    def _to_entity(cls, record: RunRecord) -> dict[str, object]:
        entity: dict[str, object] = {
            "PartitionKey": cls._partition(record.key),
            "RowKey": _RUN_ROW,
            "runbook_id": record.runbook_id,
            "run_id": record.run_id,
            "resource_id": record.resource_id,
            "started_by": record.started_by,
            "state": record.state.value,
            "parameters": json.dumps(dict(record.parameters), sort_keys=True),
            "fencing_token": record.fencing_token,
            "version": record.version,
        }
        for name in ("current_stage", "last_error", "created_at", "updated_at",
                     "runbook_version", "runbook_label", "pause_asked_by",
                     "trip", "environment"):
            value = getattr(record, name)
            if value is not None:
                entity[name] = value
        if record.runbook_sources:
            entity["runbook_sources"] = json.dumps(
                dict(record.runbook_sources), sort_keys=True)
        return entity

    @staticmethod
    def _from_props(props: dict[str, object]) -> RunRecord:
        sources = props.get("runbook_sources")
        return RunRecord(
            runbook_id=_as_str(props["runbook_id"]),
            run_id=_as_str(props["run_id"]),
            resource_id=_as_str(props["resource_id"]),
            started_by=_as_str(props["started_by"]),
            state=RunState(_as_str(props["state"])),
            # Runs saved before the rename have them under "inputs".
            parameters=_str_map(json.loads(_as_str(
                props["parameters"] if "parameters" in props else props["inputs"]))),
            current_stage=_opt_str(props.get("current_stage")),
            last_error=_opt_str(props.get("last_error")),
            fencing_token=_as_int(props["fencing_token"]),
            version=_as_int(props["version"]),
            created_at=_opt_datetime(props.get("created_at")),
            updated_at=_opt_datetime(props.get("updated_at")),
            runbook_version=_opt_str(props.get("runbook_version")),
            runbook_label=_opt_str(props.get("runbook_label")),
            pause_asked_by=_opt_str(props.get("pause_asked_by")),
            trip=_opt_str(props.get("trip")),
            environment=_opt_str(props.get("environment")),
            runbook_sources=(
                _str_map(json.loads(_as_str(sources))) if sources is not None else {}
            ),
        )

    def get(self, key: str) -> RunRecord | None:
        try:
            props, _etag = self._backend.get_entity(self._partition(key), _RUN_ROW)
        except ResourceNotFoundError:
            return None
        return self._from_props(props)

    def put_if_absent(self, record: RunRecord) -> bool:
        try:
            self._backend.create_entity(self._to_entity(record))
        except ResourceExistsError:
            return False
        return True

    def update(self, record: RunRecord, *, expected_version: int) -> bool:
        entity = self._to_entity(record)
        try:
            props, etag = self._backend.get_entity(
                str(entity["PartitionKey"]), _RUN_ROW
            )
        except ResourceNotFoundError:
            return False
        if _as_int(props["version"]) != expected_version:
            return False
        try:
            self._backend.replace_entity(entity, etag=etag)
        except (ResourceModifiedError, ResourceNotFoundError):
            return False
        return True


# --------------------------------------------------------------------------- #
# Audit
# --------------------------------------------------------------------------- #


class AuditTableBackend(Protocol):
    """The two Table primitives the audit store needs: insert, and read a
    partition. There is deliberately no replace or delete."""

    def create_entity(self, entity: dict[str, object]) -> None:
        """Insert `entity`. Raise ``ResourceExistsError`` if the row exists."""
        ...

    def query_partition(self, partition_key: str) -> list[dict[str, object]]:
        """Every row in `partition_key` (any order)."""
        ...


def _audit_row_key(sequence: int) -> str:
    # Zero-padded so rows sort by sequence in the table explorer too.
    return f"{sequence:010d}"


class AzureTableAuditSink(ChainedAuditSink):
    """Durable, append-only `AuditSink` (and `AuditReader`) over an Azure Table.

    One row per record: ``PartitionKey=encode(runbook_id|run_id)``,
    ``RowKey=<sequence, zero-padded>``. The row holds the record's canonical
    JSON (``payload``), the previous record's hash (``prev_hash``) and its own
    (``hash``), plus a few plain columns (``sequence``, ``action``, ``stage``,
    ``emitted_at``) for browsing.

    Append-only: the sink only Inserts. Two writers can never take the same
    sequence, because the second Insert gets HTTP 409; `ChainedAuditSink` then
    re-reads the head of the trail and tries the next sequence, a few times at
    most. Use a table of its own (not the lock/ledger/run table).

    What it does not do: Azure Table cannot refuse an update or delete from
    someone with data-write rights. The hash chain makes such a change visible
    to `verify_chain`; for storage that refuses changes outright, use blob
    storage with an immutability policy.
    """

    def __init__(self, backend: AuditTableBackend, *, max_attempts: int = 5) -> None:
        super().__init__(max_attempts=max_attempts)
        self._backend = backend

    @staticmethod
    def _partition(runbook_id: str, run_id: str) -> str:
        return encode_key_segment(f"{runbook_id}|{run_id}")

    def read_run(self, runbook_id: str, run_id: str) -> list[StoredAuditRecord]:
        rows: list[StoredAuditRecord] = []
        for props in self._backend.query_partition(self._partition(runbook_id, run_id)):
            try:
                payload = json.loads(_as_str(props.get("payload")))
            except (TypeError, ValueError):
                payload = {"sequence": props.get("sequence", 0), "unreadable": True}
            if not isinstance(payload, dict):
                payload = {"sequence": props.get("sequence", 0), "unreadable": True}
            rows.append(StoredAuditRecord(
                payload=payload,
                prev_hash=str(props.get("prev_hash", "")),
                record_hash=str(props.get("hash", "")),
            ))
        return sorted(rows, key=lambda r: r.sequence)

    def _try_write(self, entry: ChainedEntry, head: ChainHead) -> int:
        record = entry.record
        entity: dict[str, object] = {
            "PartitionKey": self._partition(record.runbook_id, record.run_id),
            "RowKey": _audit_row_key(entry.sequence),
            "sequence": entry.sequence,
            "action": record.action,
            "emitted_at": record.emitted_at,
            "payload": canonical_json(entry.payload),
            "prev_hash": entry.prev_hash,
            "hash": entry.record_hash,
        }
        if record.stage is not None:
            entity["stage"] = record.stage.value
        try:
            self._backend.create_entity(entity)
        except ResourceExistsError as exc:
            raise AuditAppendConflict(str(exc)) from exc
        return 0


# --------------------------------------------------------------------------- #
# Approvals
# --------------------------------------------------------------------------- #


class AzureTableApprovalStore:
    """Insert-only `ApprovalStore` over an Azure Table of its own.

    One row per approval: ``PartitionKey=encode(runbook_id|run_id)``,
    ``RowKey=encode(stage_id)``. The store only Inserts, so the first approval
    for a stage stands (a second Insert gets HTTP 409 and changes nothing).

    Keep it in its own table so it can have its own access grant: the identity
    that runs runbooks gets read access only, the approving identity gets write
    access. A missing table reads as "no approvals yet".
    """

    def __init__(self, backend: AuditTableBackend) -> None:
        self._backend = backend

    @staticmethod
    def _partition(runbook_id: str, run_id: str) -> str:
        return encode_key_segment(run_key(runbook_id, run_id))

    def insert(self, runbook_id: str, run_id: str, approval: Approval) -> bool:
        entity: dict[str, object] = {
            "PartitionKey": self._partition(runbook_id, run_id),
            "RowKey": encode_key_segment(approval.stage_id),
            "stage_id": approval.stage_id,
            "approved_by": approval.approved_by,
            "reference": approval.reference,
        }
        if approval.approved_at is not None:
            entity["approved_at"] = approval.approved_at
        try:
            self._backend.create_entity(entity)
        except ResourceExistsError:
            return False
        return True

    def list(self, runbook_id: str, run_id: str) -> list[Approval]:
        try:
            rows = self._backend.query_partition(self._partition(runbook_id, run_id))
        except ResourceNotFoundError:  # the table was never created: no approvals
            return []
        return [
            Approval(
                stage_id=_as_str(props["stage_id"]),
                approved_by=_as_str(props["approved_by"]),
                reference=_as_str(props.get("reference", "")),
                approved_at=_opt_datetime(props.get("approved_at")),
            )
            for props in rows
        ]


# The partition a write probe uses. Real approval partitions are
# encode(runbook_id|run_id), and runbook ids never start with "@", so a probe
# row can never be read as an approval.
PROBE_PARTITION = "@astromech-write-probe"


class WriteProbeClient(Protocol):
    """The three `TableClient` calls `can_write_table` makes."""

    def create_entity(self, entity: dict[str, object]) -> object: ...
    def delete_entity(self, partition_key: str, row_key: str) -> object: ...
    def create_table(self) -> object: ...


def can_write_table(client: WriteProbeClient) -> bool:
    """True if the signed-in identity can add a row to `client`'s table.

    It tries: it inserts a throwaway row under `PROBE_PARTITION`, then deletes
    it. An HTTP 403 means it cannot. A missing table is created first, because
    an identity that can create the table can also write to it (an identity
    with a grant on the one table only gets 403 there too).

    Raises:
        HttpResponseError: For any answer other than success, 403 or 404 (no
            sign-in, a network fault): the caller cannot tell, so it must stop.
    """
    from uuid import uuid4

    from azure.core.exceptions import HttpResponseError

    row_key = uuid4().hex
    for attempt in (1, 2):
        try:
            client.create_entity(entity={"PartitionKey": PROBE_PARTITION, "RowKey": row_key})
        except ResourceNotFoundError:
            if attempt == 2:
                raise
            try:
                client.create_table()
            except ResourceExistsError:
                pass  # someone made it in between
            except HttpResponseError as exc:
                if exc.status_code == 403:
                    return False
                raise
            continue
        except HttpResponseError as exc:
            if exc.status_code == 403:
                return False
            raise
        try:
            client.delete_entity(partition_key=PROBE_PARTITION, row_key=row_key)
        except HttpResponseError:
            pass  # a leftover probe row is harmless: it is never read as an approval
        return True
    return False  # not reached: the loop returns or raises
