from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from azure.core.credentials import AccessToken
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)

from astromech.approvals import Approval
from astromech.audit import AuditRecord, StoredAuditRecord, audit_payload
from astromech.ledger import LedgerRecord
from astromech.nativeedge import CommandResult
from astromech.runs import RunRecord


class FakeTokenCredential:
    """Minimal `TokenCredential` for tests — a credential handle that is passed to
    clients but never actually exercised for a token in unit tests."""

    def get_token(self, *scopes: str, **kwargs: object) -> AccessToken:
        return AccessToken("fake-token", 0)


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 7, 21, 12, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta


class InMemoryLockStore:
    def __init__(self) -> None:
        self._rows: dict[str, tuple[int, datetime]] = {}

    def read(self, key: str) -> tuple[int, datetime] | None:
        return self._rows.get(key)

    def insert(self, key: str, token: int, expires_at: datetime) -> bool:
        if key in self._rows:
            return False
        self._rows[key] = (token, expires_at)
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
        current = self._rows.get(key)
        if current is None or current != (expected_token, expected_expires_at):
            return False
        self._rows[key] = (token, expires_at)
        return True


class InMemoryLedgerStore:
    def __init__(self) -> None:
        self._rows: dict[str, LedgerRecord] = {}

    def get(self, key: str) -> LedgerRecord | None:
        return self._rows.get(key)

    def put_if_absent(self, record: LedgerRecord) -> bool:
        if record.key in self._rows:
            return False
        self._rows[record.key] = record
        return True

    def update(self, record: LedgerRecord, *, expected_version: int) -> bool:
        current = self._rows.get(record.key)
        if current is None or current.version != expected_version:
            return False
        self._rows[record.key] = record
        return True


class InMemoryRunStore:
    def __init__(self) -> None:
        self._rows: dict[str, RunRecord] = {}

    def get(self, key: str) -> RunRecord | None:
        return self._rows.get(key)

    def put_if_absent(self, record: RunRecord) -> bool:
        if record.key in self._rows:
            return False
        self._rows[record.key] = record
        return True

    def update(self, record: RunRecord, *, expected_version: int) -> bool:
        current = self._rows.get(record.key)
        if current is None or current.version != expected_version:
            return False
        self._rows[record.key] = record
        return True


class InMemoryAuditSink:
    def __init__(self) -> None:
        self.records: list[AuditRecord] = []
        self._seq: dict[tuple[str, str], int] = {}

    def append(self, record: AuditRecord) -> int:
        run = (record.runbook_id, record.run_id)
        seq = self._seq.get(run, 0) + 1
        self._seq[run] = seq
        self.records.append(replace(record, sequence=seq))
        return seq

    def read_run(self, runbook_id: str, run_id: str) -> list[StoredAuditRecord]:
        return [
            StoredAuditRecord(audit_payload(r), "", "")
            for r in self.records if (r.runbook_id, r.run_id) == (runbook_id, run_id)
        ]


class FlakyAuditSink(InMemoryAuditSink):
    """An `InMemoryAuditSink` that fails once on each action in `fail_on`."""

    def __init__(self, *fail_on: str) -> None:
        super().__init__()
        self.fail_on = set(fail_on)

    def append(self, record: AuditRecord) -> int:
        if record.action in self.fail_on:
            self.fail_on.discard(record.action)
            raise OSError(f"audit store unreachable ({record.action})")
        return super().append(record)


class InMemoryApprovalStore:
    """In-memory insert-only `ApprovalStore`."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], Approval] = {}

    def insert(self, runbook_id: str, run_id: str, approval: Approval) -> bool:
        key = (runbook_id, run_id, approval.stage_id)
        if key in self.rows:
            return False
        self.rows[key] = approval
        return True

    def list(self, runbook_id: str, run_id: str) -> list[Approval]:
        return [a for (rb, run, _s), a in self.rows.items() if (rb, run) == (runbook_id, run_id)]


class FakeLRO:
    """In-memory `LongRunningOperation`.

    Failure modes (mutually exclusive, checked in order):
    - ``timeout=True``          → raises ``PollerTimeout`` (local timeout, IN_PROGRESS)
    - ``terminal_failure=True`` → raises ``ProviderTerminalFailure`` (→ FAILED)
    - ``fail=True``             → raises ``RuntimeError`` (uncategorised, IN_PROGRESS)
    """

    def __init__(
        self,
        token: str = "ct-1",
        *,
        result: object = None,
        status: str = "Succeeded",
        fail: bool = False,
        timeout: bool = False,
        terminal_failure: bool = False,
    ) -> None:
        self._token = token
        self._result = result
        self._status = status
        self._fail = fail
        self._timeout = timeout
        self._terminal_failure = terminal_failure
        self.result_calls = 0

    def done(self) -> bool:
        return True

    def status(self) -> str:
        return self._status

    def result(self) -> object:
        self.result_calls += 1
        if self._timeout:
            from astromech.operations import PollerTimeout
            raise PollerTimeout(self._status)
        if self._terminal_failure:
            from astromech.operations import ProviderTerminalFailure
            raise ProviderTerminalFailure(self._status)
        if self._fail:
            raise RuntimeError(self._status)  # uncategorised post-issuance exception
        return self._result

    def continuation_token(self) -> str:
        return self._token


class FakePollerFactory:
    """Records the token it was resumed with; returns a preset or default poller."""

    def __init__(self, poller: FakeLRO | None = None) -> None:
        self._poller = poller
        self.resumed_with: str | None = None

    def resume(self, continuation_token: str) -> FakeLRO:
        self.resumed_with = continuation_token
        return self._poller if self._poller is not None else FakeLRO(token=continuation_token)


class FakeTableBackend:
    """In-memory stand-in for the Azure Table data plane used by the real stores.

    Faithfully reproduces the two behaviours the stores depend on and raises the
    SAME `azure.core.exceptions` types the real `TableClient` raises, so the
    stores' except-clauses are exercised exactly as in production:

    - `create_entity` on an existing (PartitionKey, RowKey) -> ResourceExistsError
      (HTTP 409).
    - `replace_entity` with a stale ETag -> ResourceModifiedError (HTTP 412); on a
      vanished row -> ResourceNotFoundError (HTTP 404).

    Every successful write bumps a monotonic ETag, giving real optimistic-
    concurrency semantics.
    """

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], tuple[dict[str, object], str]] = {}
        self._etag = 0

    def _next_etag(self) -> str:
        self._etag += 1
        return f'W/"etag-{self._etag}"'

    @staticmethod
    def _props(entity: dict[str, object]) -> dict[str, object]:
        return {
            k: v for k, v in entity.items() if k not in ("PartitionKey", "RowKey")
        }

    def create_entity(self, entity: dict[str, object]) -> None:
        key = (str(entity["PartitionKey"]), str(entity["RowKey"]))
        if key in self._rows:
            raise ResourceExistsError(f"entity {key} already exists")
        self._rows[key] = (self._props(entity), self._next_etag())

    def get_entity(
        self, partition_key: str, row_key: str
    ) -> tuple[dict[str, object], str]:
        row = self._rows.get((partition_key, row_key))
        if row is None:
            raise ResourceNotFoundError(f"entity {(partition_key, row_key)} absent")
        props, etag = row
        return dict(props), etag

    def replace_entity(self, entity: dict[str, object], *, etag: str) -> None:
        key = (str(entity["PartitionKey"]), str(entity["RowKey"]))
        row = self._rows.get(key)
        if row is None:
            raise ResourceNotFoundError(f"entity {key} absent")
        if row[1] != etag:
            raise ResourceModifiedError(f"etag mismatch for {key}")
        self._rows[key] = (self._props(entity), self._next_etag())


class FakeRunner:
    """In-memory NativeCommandRunner: records the argv it was handed and returns
    scripted CommandResults in order (no real process)."""

    def __init__(self, results: list[CommandResult]) -> None:
        self._results = list(results)
        self.calls: list[list[str]] = []
        self.last_argv: list[str] | None = None

    def run(self, argv: list[str]) -> CommandResult:
        self.last_argv = argv
        self.calls.append(argv)
        if not self._results:
            raise AssertionError("FakeRunner ran out of scripted results")
        return self._results.pop(0)


class FakeSleeper:
    """Deterministic async sleep double. Each `sleep()` records its duration and
    blocks on a per-call event the test releases with `release_next()`, so a
    heartbeat loop advances exactly one tick per release."""

    def __init__(self) -> None:
        self.durations: list[float] = []
        self._gates: list[asyncio.Event] = []
        self._arrived = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.durations.append(seconds)
        gate = asyncio.Event()
        self._gates.append(gate)
        self._arrived.set()
        await gate.wait()

    async def wait_for_sleep(self) -> None:
        """Await until a sleep() call is parked and waiting to be released."""
        await self._arrived.wait()
        self._arrived.clear()

    def release_next(self) -> None:
        """Release the oldest parked sleep so the caller proceeds one tick."""
        self._gates.pop(0).set()


class BlockingWork:
    """A synchronous callable that blocks a real worker thread until `release()` is
    called, then returns a preset value. Records when the thread actually started and
    finished so a test can assert the lease was not released while the thread lived."""

    def __init__(self, value: object = "done") -> None:
        self._gate = threading.Event()
        self._value = value
        self.started = threading.Event()
        self.finished = threading.Event()

    def __call__(self) -> object:
        self.started.set()
        self._gate.wait()
        self.finished.set()
        return self._value

    def release(self) -> None:
        self._gate.set()


class RecordingSleeper:
    """A `Sleeper` that records each requested duration and returns immediately, so a
    backoff loop's cadence is asserted without any real wait (unlike `FakeSleeper`, which
    parks each call for the heartbeat-determinism tests)."""

    def __init__(self) -> None:
        self.durations: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.durations.append(seconds)


class InMemoryAuditTable:
    """In-memory `AuditTableBackend`: Insert (409 on an existing row) and
    partition reads. `rows` is exposed so tests can tamper with stored rows."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, object]] = {}
        self.inserts = 0

    def create_entity(self, entity: dict[str, object]) -> None:
        key = (str(entity["PartitionKey"]), str(entity["RowKey"]))
        if key in self.rows:
            raise ResourceExistsError("entity already exists")
        self.inserts += 1
        self.rows[key] = dict(entity)

    def query_partition(self, partition_key: str) -> list[dict[str, object]]:
        return [dict(v) for (pk, _rk), v in self.rows.items() if pk == partition_key]


class InMemoryAppendBlobs:
    """In-memory `AppendBlobBackend`. `immutable` stands for the container's
    policy; `blobs` is exposed so tests can look at (or tamper with) content."""

    def __init__(self, *, immutable: bool = True) -> None:
        self.immutable = immutable
        self.blobs: dict[str, bytearray] = {}
        self.container_created = False

    @property
    def container_name(self) -> str:
        return "astromech-audit"

    def container_is_immutable(self) -> bool:
        return self.immutable

    def ensure_container(self) -> None:
        self.container_created = True

    def create_if_missing(self, blob_name: str) -> None:
        self.blobs.setdefault(blob_name, bytearray())

    def read(self, blob_name: str) -> bytes | None:
        blob = self.blobs.get(blob_name)
        return None if blob is None else bytes(blob)

    def append(self, blob_name: str, data: bytes, *, expected_size: int) -> None:
        from astromech.blobaudit import AppendPositionConflict

        blob = self.blobs[blob_name]
        if len(blob) != expected_size:
            raise AppendPositionConflict("append position condition not met")
        blob.extend(data)
