"""A write-once audit store: one append blob per run, under an immutability policy.

Azure Blob Storage can lock a container with a time-based retention policy that
allows *protected append writes*. Inside such a container a blob can be created
and appended to, but no one (not the writer, not an account owner) can change
or delete what is already there until the retention period ends. Once the policy
is **locked** it cannot be shortened or removed either. That is what makes this
store refuse edits outright, where the Table store can only show them.

Astromech does not set the policy: it is a management-plane setting, made once
when the storage is set up (see ``docs/core-spine-components.md``). What
Astromech does is refuse to write to a container that has no immutability
policy or legal hold, unless told the store is an emulator or a trial
(``require_immutable=False``).

Each run's trail is one append blob, ``<runbook_id>/<run_id>.jsonl`` (both parts
percent-encoded), holding the same hash-chained JSON lines as
`JsonLinesAuditSink` (both are `ChainedAuditSink`s). Each record is one Append Block guarded by the
append-position condition, so two writers can never interleave: the one whose
expected position is stale gets HTTP 412, re-reads the blob and tries again.
"""

from __future__ import annotations

from typing import Protocol
from urllib.parse import quote

from azure.core import MatchConditions
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.storage.blob import ContainerClient

from .audit import (
    AuditAppendConflict,
    AuditRecord,
    AuditWriteError,
    ChainedAuditSink,
    ChainedEntry,
    ChainHead,
    StoredAuditRecord,
    head_of,
    parse_audit_lines,
)


class AppendPositionConflict(AuditAppendConflict):
    """Another writer appended first: the blob is not the expected length."""


class AppendBlobBackend(Protocol):
    """The few Blob operations the audit store needs. There is no overwrite or
    delete here, and under an immutability policy the service refuses both."""

    @property
    def container_name(self) -> str: ...

    def container_is_immutable(self) -> bool:
        """True if the container has an immutability policy or a legal hold."""
        ...

    def ensure_container(self) -> None:
        """Create the container if it is missing."""
        ...

    def create_if_missing(self, blob_name: str) -> None:
        """Create an empty append blob, leaving an existing one untouched."""
        ...

    def read(self, blob_name: str) -> bytes | None:
        """The blob's content, or None if it does not exist."""
        ...

    def append(self, blob_name: str, data: bytes, *, expected_size: int) -> None:
        """Append one block, only if the blob is exactly `expected_size` bytes.
        Raise `AppendPositionConflict` if it is not."""
        ...


class AzureAppendBlobBackend:
    """`AppendBlobBackend` over ``azure.storage.blob.ContainerClient``."""

    def __init__(self, container: ContainerClient) -> None:
        self._container = container

    @property
    def container_name(self) -> str:
        return str(self._container.container_name)

    def container_is_immutable(self) -> bool:
        props = self._container.get_container_properties()
        return bool(props.has_immutability_policy or props.has_legal_hold)

    def ensure_container(self) -> None:
        try:
            self._container.create_container()
        except ResourceExistsError:
            pass

    def create_if_missing(self, blob_name: str) -> None:
        # IfMissing (If-None-Match: *) so an existing trail is never reset:
        # without it, Create Append Blob would replace the blob.
        try:
            self._container.get_blob_client(blob_name).create_append_blob(
                match_condition=MatchConditions.IfMissing
            )
        except (ResourceExistsError, ResourceModifiedError):
            pass

    def read(self, blob_name: str) -> bytes | None:
        try:
            return self._container.download_blob(blob_name).readall()
        except ResourceNotFoundError:
            return None

    def append(self, blob_name: str, data: bytes, *, expected_size: int) -> None:
        try:
            self._container.get_blob_client(blob_name).append_block(
                data, appendpos_condition=expected_size
            )
        except HttpResponseError as exc:
            if exc.status_code == 412:
                raise AppendPositionConflict(str(exc)) from exc
            raise


def audit_blob_name(runbook_id: str, run_id: str) -> str:
    """``<runbook_id>/<run_id>.jsonl``, each part percent-encoded (reversible, so
    two runs can never share a blob)."""
    return f"{quote(runbook_id, safe='')}/{quote(run_id, safe='')}.jsonl"


class AppendBlobAuditSink(ChainedAuditSink):
    """Write-once `AuditSink` (and `AuditReader`) over append blobs.

    The chaining and retry come from `ChainedAuditSink`; this class adds the
    blob I/O and the immutability check.

    Args:
        backend: The container to write to.
        require_immutable: Refuse to write unless the container has an
            immutability policy or legal hold (the default). Turn off only for
            an emulator or a trial.
        max_attempts: How many times to retry an append that lost a race.
    """

    def __init__(
        self,
        backend: AppendBlobBackend,
        *,
        require_immutable: bool = True,
        max_attempts: int = 5,
    ) -> None:
        super().__init__(max_attempts=max_attempts)
        self._backend = backend
        self._require_immutable = require_immutable
        self._checked = False

    def ensure_container(self) -> None:
        """Create the container if it is missing (it then has no policy yet)."""
        self._backend.ensure_container()

    def check_ready(self) -> None:
        """Raise `AuditWriteError` if writing would not be write-once."""
        if self._checked or not self._require_immutable:
            self._checked = True
            return
        if not self._backend.container_is_immutable():
            raise AuditWriteError(
                f"audit container {self._backend.container_name!r} has no "
                "immutability policy, so its records could be changed or deleted. "
                "Add a time-based retention policy with protected append writes "
                "(see docs/core-spine-components.md). For an emulator or a trial "
                "only, pass --audit-allow-mutable"
            )
        self._checked = True

    def _read_head(self, runbook_id: str, run_id: str) -> ChainHead:
        name = audit_blob_name(runbook_id, run_id)
        data = self._backend.read(name)
        if data is None:
            self._backend.create_if_missing(name)
            data = self._backend.read(name) or b""
        return head_of(parse_audit_lines(data.decode("utf-8")), len(data))

    def _try_write(self, entry: ChainedEntry, head: ChainHead) -> int:
        # The append-position condition raises AppendPositionConflict (an
        # AuditAppendConflict) when another writer moved the end of the blob.
        data = entry.line.encode("utf-8")
        name = audit_blob_name(entry.record.runbook_id, entry.record.run_id)
        self._backend.append(name, data, expected_size=head.position)
        return head.position + len(data)

    def append(self, record: AuditRecord) -> int:
        self.check_ready()
        return super().append(record)

    def read_run(self, runbook_id: str, run_id: str) -> list[StoredAuditRecord]:
        data = self._backend.read(audit_blob_name(runbook_id, run_id))
        return parse_audit_lines(data.decode("utf-8")) if data else []
