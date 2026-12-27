"""Integration tests for the real azure-data-tables adapter against Azurite.

These exercise `AzureDataTablesBackend` (and the stores on top of it) against a
LOCAL Azurite Table emulator with REAL Table semantics (409 on duplicate insert,
412 on stale-ETag replace). They are skipped automatically when Azurite is not
reachable, so the default unit suite stays no-live-Azure.

Run Azurite Table first, e.g.:
    azurite-table --silent --location <dir> --tableHost 127.0.0.1 --tablePort 10002
"""

from __future__ import annotations

import contextlib
import functools
import socket
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest

from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)

from astromech.ledger import OperationLedger
from astromech.locking import FencedLock, FencingError
from astromech.models import OperationState
from astromech.tablestore import (
    AzureDataTablesBackend,
    AzureTableLedgerStore,
    AzureTableLockStore,
)
from tests.doubles import FakeClock
from tests.stages import APPLY

# Well-known Azurite development connection string (no real secret).
_AZURITE_CONN = (
    "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
    "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6t"
    "q/K1SZFPTOtr/KBHBeksoGMGw==;"
    "TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;"
)

_T0 = datetime(2026, 7, 21, 12, 0, 0, tzinfo=timezone.utc)
_T1 = _T0 + timedelta(minutes=5)
_T2 = _T0 + timedelta(minutes=10)

pytest.importorskip("azure.data.tables")
from azure.data.tables import TableClient  # noqa: E402

pytestmark = pytest.mark.io

_TABLE_PORT, _BLOB_PORT = 10002, 10000


@functools.cache
def _listening(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
    except OSError:
        return False
    return True


def _need_azurite(*ports: int) -> None:
    """Skip unless Azurite is running. Asks the port, as the Azure SDK retries
    for up to two minutes before it says that nothing is there."""
    for port in ports:
        if not _listening(port):
            pytest.skip(f"Azurite is not running on port {port}")


@pytest.fixture
def table_client() -> Iterator[TableClient]:
    _need_azurite(_TABLE_PORT)
    name = "drtest" + uuid.uuid4().hex
    client = TableClient.from_connection_string(_AZURITE_CONN, table_name=name)
    client.create_table()
    try:
        yield client
    finally:
        client.delete_table()
        client.close()


def _backend(client: TableClient) -> AzureDataTablesBackend:
    return AzureDataTablesBackend(client)


def test_create_entity_duplicate_raises_resource_exists(
    table_client: TableClient,
) -> None:
    backend = _backend(table_client)
    entity = {"PartitionKey": "p", "RowKey": "r", "token": 1}
    backend.create_entity(dict(entity))
    with pytest.raises(ResourceExistsError):
        backend.create_entity(dict(entity))


def test_get_entity_absent_raises_not_found(table_client: TableClient) -> None:
    with pytest.raises(ResourceNotFoundError):
        _backend(table_client).get_entity("p", "missing")


def test_replace_with_stale_etag_raises_modified(table_client: TableClient) -> None:
    backend = _backend(table_client)
    backend.create_entity({"PartitionKey": "p", "RowKey": "r", "token": 1})
    _props, etag = backend.get_entity("p", "r")
    # First replace succeeds and rotates the ETag.
    backend.replace_entity({"PartitionKey": "p", "RowKey": "r", "token": 2}, etag=etag)
    # Reusing the now-stale ETag must be rejected server-side (HTTP 412).
    with pytest.raises(ResourceModifiedError):
        backend.replace_entity(
            {"PartitionKey": "p", "RowKey": "r", "token": 3}, etag=etag
        )


def test_lock_store_over_real_table_round_trips(table_client: TableClient) -> None:
    store = AzureTableLockStore(_backend(table_client))
    rid = "/subscriptions/0/resourceGroups/rg/providers/Example.Provider/things/s"
    assert store.insert(rid, 1, _T1) is True
    assert store.read(rid) == (1, _T1)
    assert store.insert(rid, 1, _T1) is False
    assert store.replace(rid, 2, _T2, expected_token=1, expected_expires_at=_T1) is True
    assert store.read(rid) == (2, _T2)
    assert (
        store.replace(rid, 9, _T2, expected_token=1, expected_expires_at=_T1) is False
    )


def test_fencedlock_over_real_table_released_lease_cannot_renew(
    table_client: TableClient,
) -> None:
    lock = FencedLock(AzureTableLockStore(_backend(table_client)), FakeClock())
    lease = lock.acquire("k", timedelta(minutes=5))
    lock.release(lease)
    with pytest.raises(FencingError):
        lock.renew(lease, timedelta(minutes=5))


def test_ledger_lifecycle_over_real_table(table_client: TableClient) -> None:
    ledger = OperationLedger(AzureTableLedgerStore(_backend(table_client)), FakeClock())
    rec = ledger.record_intent(
        runbook_id="sample", run_id="run1",
        stage=APPLY,
        resource_id="/subscriptions/0/things/s",
        intent="force-apply",
        fencing_token=3,
        observed_pre_state="secondary",
        expected_post_condition="primary",
    )
    rec = ledger.begin(rec, fencing_token=3)
    rec = ledger.complete(rec, fencing_token=3, observed_post_state="primary")
    assert rec.state is OperationState.COMPLETED
    assert (
        ledger.stage_state("sample", "run1", APPLY, "/subscriptions/0/things/s")
        is OperationState.COMPLETED
    )


# ---- the durable audit store ------------------------------------------------ #

from astromech.audit import AuditEmitter, AuditWriteError, verify_chain  # noqa: E402
from astromech.tablestore import AzureTableAuditSink  # noqa: E402


def _audit(emitter: AuditEmitter, action: str) -> int:
    return emitter.emit(
        runbook_id="sample", run_id="run1", stage=APPLY, action=action,
        request_claims="{}", human_identity="alice", workload_identity="mi",
        approval_ref="", fencing_token=1, before_state=None, after_state=None,
        rpo_snapshot=None, artifact_digests=(), native_exit_codes=(),
        ledger_ref="k",
    ).sequence


def test_audit_store_over_real_table_appends_races_and_verifies(
    table_client: TableClient,
) -> None:
    first = AzureTableAuditSink(_backend(table_client))
    second = AzureTableAuditSink(_backend(table_client))
    clock = FakeClock()
    assert _audit(AuditEmitter(first, clock), "begin") == 1
    assert _audit(AuditEmitter(second, clock), "other") == 2
    assert _audit(AuditEmitter(first, clock), "complete") == 3  # 409, then retry
    rows = first.read_run("sample", "run1")
    assert [r.sequence for r in rows] == [1, 2, 3]
    assert verify_chain(rows, runbook_id="sample", run_id="run1").ok


def test_audit_store_over_real_table_shows_an_edit(table_client: TableClient) -> None:
    sink = AzureTableAuditSink(_backend(table_client))
    emitter = AuditEmitter(sink, FakeClock())
    for action in ("begin", "approval-recorded", "complete"):
        _audit(emitter, action)
    # Someone with data-write rights edits a row directly in the table.
    (row,) = [e for e in table_client.query_entities("RowKey eq '0000000002'")]
    row["payload"] = str(row["payload"]).replace('"alice"', '"mallory"')
    table_client.upsert_entity(row)
    report = verify_chain(sink.read_run("sample", "run1"),
                          runbook_id="sample", run_id="run1")
    assert report.problems == ("record 2 was changed after it was written",)


def test_cli_end_to_end_writes_the_audit_to_its_own_table() -> None:
    import io

    from astromech.cli import main
    from tests import cli_runbook

    _need_azurite(_TABLE_PORT)
    cli_runbook.reset()
    suffix = uuid.uuid4().hex[:12]
    common = ["--runbook", "tests.cli_runbook:deploy", "--run-id", "42",
              "--table-connection-string", _AZURITE_CONN,
              "--table-name", "astrostate" + suffix,
              "--approvals-table", "astroappr" + suffix,
              "--audit-store", "table", "--audit-table", "astroaudit" + suffix]

    def cli(*argv: str) -> tuple[int, str]:
        out = io.StringIO()
        return main([argv[0], *common, *argv[1:]], environ={}, stdout=out), out.getvalue()

    try:
        code, text = cli("run", "--resource", "/res/db")
        assert code == 2, text
        assert cli("approve", "--stage", "apply", "--by", "alice")[0] == 0
        assert cli("run", "--resource", "/res/db")[0] == 0
        code, text = cli("audit")
        assert code == 0, text
        assert "approval-recorded [apply] by alice" in text
        assert "Hash chain intact" in text
        audit_client = TableClient.from_connection_string(
            _AZURITE_CONN, table_name="astroaudit" + suffix)
        assert len(list(audit_client.list_entities())) >= 5
    finally:
        cli_runbook.reset()
        for name in ("astrostate" + suffix, "astroaudit" + suffix, "astroappr" + suffix):
            with contextlib.suppress(Exception):  # never hide the real result
                TableClient.from_connection_string(
                    _AZURITE_CONN, table_name=name).delete_table()


# ---- the write-once audit store (append blobs) ------------------------------ #

_AZURITE_BLOB_CONN = (
    "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
    "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6t"
    "q/K1SZFPTOtr/KBHBeksoGMGw==;"
    "BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;"
    "TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;"
)

pytest.importorskip("azure.storage.blob")
from azure.storage.blob import ContainerClient  # noqa: E402

from astromech.blobaudit import (  # noqa: E402
    AppendBlobAuditSink,
    AppendPositionConflict,
    AzureAppendBlobBackend,
)


@pytest.fixture
def container() -> Iterator[ContainerClient]:
    _need_azurite(_BLOB_PORT)
    client = ContainerClient.from_connection_string(
        _AZURITE_BLOB_CONN, container_name="audit" + uuid.uuid4().hex[:20])
    client.create_container()
    try:
        yield client
    finally:
        client.delete_container()
        client.close()


def test_append_blob_backend_guards_the_append_position(container: ContainerClient) -> None:
    backend = AzureAppendBlobBackend(container)
    backend.create_if_missing("r/1.jsonl")
    backend.append("r/1.jsonl", b"one\n", expected_size=0)
    with pytest.raises(AppendPositionConflict):
        backend.append("r/1.jsonl", b"two\n", expected_size=0)  # stale position
    backend.create_if_missing("r/1.jsonl")  # must not reset the existing trail
    assert backend.read("r/1.jsonl") == b"one\n"
    assert backend.read("r/missing.jsonl") is None
    # Azurite has no immutability policies, so the check reports a mutable container.
    assert backend.container_is_immutable() is False


def test_blob_audit_sink_over_real_blobs_races_and_verifies(
    container: ContainerClient,
) -> None:
    backend = AzureAppendBlobBackend(container)
    with pytest.raises(AuditWriteError, match="no immutability policy"):
        _audit(AuditEmitter(AppendBlobAuditSink(backend), FakeClock()), "begin")
    first = AppendBlobAuditSink(backend, require_immutable=False)
    second = AppendBlobAuditSink(backend, require_immutable=False)
    clock = FakeClock()
    assert _audit(AuditEmitter(first, clock), "begin") == 1
    assert _audit(AuditEmitter(second, clock), "other") == 2
    assert _audit(AuditEmitter(first, clock), "complete") == 3
    rows = second.read_run("sample", "run1")
    assert [r.sequence for r in rows] == [1, 2, 3]
    assert verify_chain(rows, runbook_id="sample", run_id="run1").ok


def test_cli_end_to_end_with_the_blob_audit_store() -> None:
    import io

    from astromech.cli import EXIT_USAGE, main
    from tests import cli_runbook

    _need_azurite(_TABLE_PORT, _BLOB_PORT)
    cli_runbook.reset()
    suffix = uuid.uuid4().hex[:12]
    container_name = "astroaudit" + suffix
    common = ["--runbook", "tests.cli_runbook:deploy", "--run-id", "43",
              "--table-connection-string", _AZURITE_BLOB_CONN,
              "--table-name", "astrostate" + suffix,
              "--approvals-table", "astroappr" + suffix,
              "--audit-store", "blob", "--audit-container", container_name]

    def cli(*argv: str) -> tuple[int, str]:
        out = io.StringIO()
        return main([argv[0], *common, *argv[1:]], environ={}, stdout=out), out.getvalue()

    try:
        code, text = cli("run", "--resource", "/res/db")
        # No immutability policy on the emulator: refused before anything runs.
        assert code == EXIT_USAGE and "no immutability policy" in text, text
        assert cli_runbook.ACTS == {}
        assert cli("run", "--resource", "/res/db", "--audit-allow-mutable")[0] == 2
        assert cli("approve", "--stage", "apply", "--by", "alice",
                   "--audit-allow-mutable")[0] == 0
        assert cli("run", "--resource", "/res/db", "--audit-allow-mutable")[0] == 0
        code, text = cli("audit")
        assert code == 0, text
        assert "approval-recorded [apply] by alice" in text
        blob = ContainerClient.from_connection_string(
            _AZURITE_BLOB_CONN, container_name=container_name
        ).download_blob("deploy/43.jsonl").readall()
        assert blob.count(b"\n") >= 5
    finally:
        cli_runbook.reset()
        for name in ("astrostate" + suffix, "astroappr" + suffix):
            with contextlib.suppress(Exception):  # never hide the real result
                TableClient.from_connection_string(
                    _AZURITE_CONN, table_name=name).delete_table()
        with contextlib.suppress(Exception):
            ContainerClient.from_connection_string(
                _AZURITE_BLOB_CONN, container_name=container_name).delete_container()


# ---- approvals in their own table ------------------------------------------ #

from astromech.approvals import Approval  # noqa: E402
from astromech.tablestore import AzureTableApprovalStore  # noqa: E402


def test_approval_store_is_insert_only_on_azurite(table_client: TableClient) -> None:
    store = AzureTableApprovalStore(_backend(table_client))
    first = Approval("apply", "alice", "https://ado.example/approval/1", _T0)
    assert store.insert("deploy", "run/7?x#y", first) is True
    assert store.insert("deploy", "run/7?x#y", Approval("apply", "mallory")) is False
    assert store.list("deploy", "run/7?x#y") == [first]


def test_a_missing_approvals_table_reads_as_none_on_azurite() -> None:
    _need_azurite(_TABLE_PORT)
    client = TableClient.from_connection_string(
        _AZURITE_CONN, table_name="nevermade" + uuid.uuid4().hex[:12])
    assert AzureTableApprovalStore(_backend(client)).list("deploy", "1") == []



# ---- the runbook version pin over real tables ------------------------------- #

from astromech.approvals import ApprovalLog, Repin  # noqa: E402
from astromech.runs import RunLog  # noqa: E402
from astromech.tablestore import AzureTableRunStore  # noqa: E402


def test_pin_and_repin_round_trip_on_azurite(table_client: TableClient) -> None:
    clock = FakeClock()
    backend = _backend(table_client)
    runs = RunLog(AzureTableRunStore(backend), clock)
    opened = runs.open(
        runbook_id="deploy", run_id="run/7?x#y", resource_id="/r", parameters={},
        started_by="p", runbook_version="a" * 64, runbook_label="1.0",
        runbook_sources={"pkg/book.py": "1" * 16, "(declaration)": "2" * 16},
    )
    assert runs.get("deploy", "run/7?x#y") == opened

    # Approvals live in a table of their own; here another run id keeps the
    # two kinds of row apart in the one test table.
    approvals = ApprovalLog(AzureTableApprovalStore(backend), clock)
    first = approvals.record_repin(
        "deploy", "run/8?x#y", Repin("a" * 64, "b" * 64, "alice", "hotfix"))
    again = approvals.record_repin(
        "deploy", "run/8?x#y", Repin("a" * 64, "b" * 64, "mallory", "x"))
    assert first.created and not again.created
    assert approvals.find_repin("deploy", "run/8?x#y", "a" * 64, "b" * 64) == first.repin
    assert approvals.get("deploy", "run/8?x#y") == {}

    moved = runs.pin("deploy", "run/7?x#y", fencing_token=1, runbook_version="b" * 64,
                     runbook_label=None, runbook_sources={})
    loaded = runs.get("deploy", "run/7?x#y")
    assert loaded == moved and loaded.runbook_version == "b" * 64
    assert loaded.runbook_label is None and dict(loaded.runbook_sources) == {}
