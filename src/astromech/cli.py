"""The `astromech` command line: how a pipeline (or an operator) drives a runbook.

Commands:

- ``astromech plan``     list a runbook's stages; with ``--run-id``, where that run is.
- ``astromech run``      run or resume a run (safe to repeat with the same run id).
- ``astromech status``   report a run's state, one line per stage.
- ``astromech pause``    ask a run that is going to stop before its next stage;
  ``run`` it again to carry on.
- ``astromech approve``  record who approved a gated stage (``--by``) and where the
  evidence is (``--evidence``); then ``run`` again.
- ``astromech reopen``   operator escape: put a stuck or failed stage back to "not
  started" so the next ``run`` tries it again.
- ``astromech repin``    approver escape: accept that the runbook's code changed
  since a run began (``--by``, ``--reason``), so the next ``run`` continues on
  the new code.
- ``astromech audit``    print a run's audit trail and check its hash chain
  (exit 0 intact, 1 broken or incomplete).
- ``astromech ui``       run a runbook, or a set of them, from a page in the browser:
  fill in its parameters, run it, approve it and watch its log. ``--store sqlite`` only.
- ``astromech scomp``    Scomp Trace: watch a live log in the browser. Read only,
  and it needs no runbook or store.
- ``astromech groups``   list and change the variable groups that runbook sets use;
  it needs no runbook or run store.

``plan``, ``run``, ``status``, ``pause``, ``approve``, ``reopen``, ``repin`` and
``audit`` also work on a runbook set: ``--set FILE`` instead of ``--runbook``,
with ``--run-id`` naming one trip through it and ``--name`` one of its runbooks,
whose own run is ``<run id>-<name>``. ``run`` without ``--name`` runs the whole
set in order. ``plan`` and ``run`` take ``--environment``, ``--group`` and
``--groups-file`` (``ASTROMECH_GROUPS_FILE``).

A run is pinned to the fingerprint of its runbook's code when it starts. If the
code has changed since, ``run``, ``approve`` and ``reopen`` do nothing and exit
5; ``status`` and ``plan`` still work and say so. ``repin`` is written to the
approvals table, so the identity that runs runbooks cannot accept its own change.

Approvals go to their own table (``--approvals-table astromechapprovals``) so the
identity that runs runbooks can be given read-only access to it: only the
identity that approves can write an approval.

By default the audit trail is written once to append blobs in a container
under an immutability policy (``--audit-store blob``, ``--audit-container``,
``--blob-endpoint``), so nobody can change it afterwards, not even the identity
that wrote it. ``--audit-store table`` writes it to its own Azure Table
(``--audit-table astromechaudit``) and ``--audit-store file`` to a local
JSON-lines file; both can be edited, so ``run`` warns every time it uses one.

``--store sqlite`` keeps state, approvals and (by default) the audit trail in one
local SQLite file (``--sqlite-path``) instead of Azure Tables, for one person on
one machine; ``blob`` is not available then.

Exit codes (the same ones `RunOutcome.exit_code` defines):

====  ====================================================================
0     done (or, for approve / reopen / plan, the command did what it said)
1     failed (the output says whether to run again or ``reopen`` the stage first)
2     waiting for approval
3     needs a look (outcome unknown, or the worker stopped part way)
4     busy (another worker holds the resource's lease; nothing was done)
5     runbook changed since the run began (nothing was done; see ``repin``)
6     paused (someone asked, or Azure is still working on a step; run the same
      run id again)
64    bad request (unknown runbook, run or stage, missing settings, ...)
====  ====================================================================

Output: plain text on stdout. Inside Azure DevOps (``TF_BUILD=True``) it also
writes logging commands: errors and warnings show up on the run summary, and the
step gets output variables ``outcome``, ``exitCode``, ``stage`` and ``runId``,
and with ``--set`` also ``runbook`` and ``runbookRunId``.
``--result-file`` writes the full result as JSON; ``--json`` prints only that JSON.

Progress: ``run`` says what it is doing as it goes, not only at the end. Each
stage gets a line when it starts and when it finishes, is skipped, waits for
approval or fails, and a script stage's output is shown line by line as it
comes. Inside Azure DevOps each stage's output is a collapsible group, the
finish lines are sections, and the step's progress shows stages done out of the
total (``task.setprogress``). Every line is flushed at once, so a pipeline log
never waits on a buffer.

Settings can come from flags or environment variables (``ASTROMECH_*``), so a
pipeline can set them once. See ``README.md`` for a sample pipeline.
"""

from __future__ import annotations

import argparse
import getpass
import importlib
import io
import json
import logging
import os
import re
import shlex
import sys
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from . import __version__, connections, groupcommands, trips
from .approvals import Approval, ApprovalLog, Repin
from .audit import (
    AuditEmitter,
    AuditReader,
    AuditWriteError,
    JsonLinesAuditSink,
    StoredAuditRecord,
    verify_chain,
)
from .clock import Clock, SystemClock
from .groups import GroupError, groups_path
from .ledger import LedgerError, OperationLedger
from .locking import FencedLock, LockConflictError, LockStore
from .models import OperationState, Stage, UnknownStageError
from .operations import PreIssuanceFailure
from .runner import (
    AsksIfNeeded,
    ParameterError,
    RunOutcome,
    RunResult,
    Runbook,
    Runner,
    StageEvent,
    StageEventKind,
    check_parameters,
    format_duration,
    read_for_approval,
)
from .runs import (
    RunError,
    RunLog,
    RunMismatchError,
    RunRecord,
    RunState,
    describe_failed,
    describe_pause,
)
from .sets import SetError, unknown_parameters, web_address
from .versioning import changed_sources, describe_change, describe_version

if TYPE_CHECKING:
    from .panel import Book, Driver
    from .panel.browsers import Browsers
    from .blobaudit import AppendBlobAuditSink

EXIT_USAGE = 64
EXIT_RUNBOOK_CHANGED = RunOutcome.RUNBOOK_CHANGED.exit_code

_log = logging.getLogger(__name__)

_RUN_STATE_CODES: Mapping[RunState, tuple[str, int]] = {
    RunState.SUCCEEDED: (RunOutcome.SUCCEEDED.value, 0),
    RunState.FAILED: (RunOutcome.FAILED.value, 1),
    RunState.WAITING_FOR_APPROVAL: (RunOutcome.WAITING_FOR_APPROVAL.value, 2),
    RunState.INDETERMINATE: (RunOutcome.INDETERMINATE.value, 3),
    RunState.PAUSED: (RunOutcome.PAUSED.value, 6),
}


class UsageError(Exception):
    """A bad request: reported plainly, exit code 64."""


# --------------------------------------------------------------------------- #
# The stores the commands work on
# --------------------------------------------------------------------------- #


@dataclass
class Services:
    """Everything a command needs to read or drive runs."""

    lock_store: LockStore
    ledger: OperationLedger
    runs: RunLog
    approvals: ApprovalLog
    audit: AuditEmitter
    clock: Clock
    workload_identity: str
    # Create what a command writes: ensure_storage(approvals=False) for run and
    # reopen (state + audit), ensure_storage(approvals=True) for approve.
    ensure_storage: Callable[..., None] = field(default=lambda **_: None)
    audit_reader: AuditReader | None = None
    # (runbook id, how many) -> its latest run ids, newest first. Only a SQLite
    # store with its audit trail in it can say.
    recent_runs: Callable[[str, int], list[str]] = field(default=lambda *_: [])
    # True if this identity can write approvals, so a run could approve its
    # own gates. `run` refuses then. False against a local emulator, where
    # there is only one identity to start with.
    runner_can_approve: Callable[[], bool] = field(default=lambda: False)

    @property
    def lock(self) -> FencedLock:
        return FencedLock(self.lock_store, self.clock)

    def lease_held(self, resource_id: str) -> bool:
        """True if some worker holds a live lease on `resource_id` right now."""
        current = self.lock_store.read(resource_id)
        return current is not None and current[1] > self.clock.now()


ServicesFactory = Callable[[argparse.Namespace, Mapping[str, str]], Services]


def table_services(args: argparse.Namespace, environ: Mapping[str, str]) -> Services:
    """Real services over Azure Tables: lock, ledger and run rows share one table;
    approvals have their own, and so does the audit trail (unless
    ``--audit-store file`` or ``blob``)."""
    from azure.core.exceptions import HttpResponseError, ResourceExistsError
    from azure.data.tables import TableClient

    from .identity import (
        azure_pipelines_credential,
        github_actions_credential,
        managed_identity_credential,
        verified_workload_identity,
    )
    from .tablestore import (
        AzureDataTablesBackend,
        AzureTableApprovalStore,
        AzureTableAuditSink,
        AzureTableLedgerStore,
        AzureTableLockStore,
        AzureTableRunStore,
        can_write_table,
    )

    # argparse checks `choices` for the flag, not for the environment. Refused
    # rather than guessed: a typo must not pick a store that can be edited.
    if args.audit_store not in _AUDIT_STORES:
        raise UsageError(
            "ASTROMECH_AUDIT_STORE must be blob, table or file, "
            f"not {args.audit_store!r}")
    # Refused rather than ranked: the caller may think the state is in Azure
    # when a leftover connection string points at an emulator.
    if args.table_connection_string and args.table_endpoint:
        raise UsageError(
            "--table-endpoint (or ASTROMECH_TABLE_ENDPOINT) cannot be used with "
            "--table-connection-string (or ASTROMECH_TABLE_CONNECTION_STRING): "
            "say where the state lives only once")

    make_client: Callable[[str], TableClient]
    credential: Any = None
    conn: str | None = None
    if args.table_connection_string:
        conn = args.table_connection_string
        # An account key is for a local emulator only, as in the PowerShell
        # module: in Azure, sign in with an identity (--table-endpoint).
        check_local_connection_string(conn, blob=args.audit_store == "blob")

        def make_client(name: str) -> TableClient:
            return TableClient.from_connection_string(
                args.table_connection_string, table_name=name)

        # An account key says nothing about who is using it.
        identity = f"{args.workload_identity or 'connection-string'} (account key: not verified)"
    elif args.table_endpoint:
        if args.credential == "azure-pipelines":
            try:
                credential = azure_pipelines_credential(environ)
            except ValueError as exc:
                raise UsageError(str(exc)) from exc
            default_identity = environ.get("AZURESUBSCRIPTION_CLIENT_ID", "")
        elif args.credential == "github-actions":
            try:
                credential = github_actions_credential(environ)
            except ValueError as exc:
                raise UsageError(str(exc)) from exc
            default_identity = environ.get("AZURE_CLIENT_ID", "")
        else:
            credential = managed_identity_credential(client_id=args.client_id)
            default_identity = args.client_id or "managed-identity"
        endpoint = args.table_endpoint

        def make_client(name: str) -> TableClient:
            return TableClient(endpoint=endpoint, table_name=name, credential=credential)

        # The identity Entra ID actually signed in, from the token; the
        # --workload-identity name (or the client id) is only its label.
        identity = verified_workload_identity(
            credential, args.workload_identity or default_identity)
    else:
        raise UsageError(
            "say where the state lives: --table-endpoint (or ASTROMECH_TABLE_ENDPOINT), "
            "or --table-connection-string for a local emulator"
        )

    names = [args.table_name.lower(), args.approvals_table.lower()]
    if args.audit_store == "table":
        names.append(args.audit_table.lower())
    if len(set(names)) != len(names):
        raise UsageError(
            "state, approvals and audit each need a table of their own: "
            "--table-name, --approvals-table and --audit-table must all differ"
        )
    client = make_client(args.table_name)
    approvals_client = make_client(args.approvals_table)
    tables = [client]
    blob_sink: AppendBlobAuditSink | None = None
    sink: AzureTableAuditSink | AppendBlobAuditSink | JsonLinesAuditSink
    if args.audit_store == "file":
        sink = JsonLinesAuditSink(args.audit_file)
    elif args.audit_store == "blob":
        blob_sink = sink = _blob_sink(args, conn, credential)
    else:
        audit_client = make_client(args.audit_table)
        tables.append(audit_client)
        sink = AzureTableAuditSink(AzureDataTablesBackend(audit_client))

    def ensure_storage(*, approvals: bool = False) -> None:
        # Running needs the state table, approving needs the approvals table;
        # each identity creates only what it writes. A 403 means the identity
        # has a grant on the table itself, not on the account: the table must
        # then exist already (create it once at setup), so carry on.
        wanted = [*tables[1:], approvals_client] if approvals else tables
        for table in wanted:
            try:
                table.create_table()
            except ResourceExistsError:
                pass
            except HttpResponseError as exc:
                if exc.status_code != 403:
                    raise
        if blob_sink is not None:
            blob_sink.ensure_container()
            try:
                blob_sink.check_ready()
            except AuditWriteError as exc:
                raise UsageError(str(exc)) from exc

    backend = AzureDataTablesBackend(client)
    clock = SystemClock()
    return Services(
        lock_store=AzureTableLockStore(backend),
        ledger=OperationLedger(AzureTableLedgerStore(backend), clock),
        runs=RunLog(AzureTableRunStore(backend), clock),
        approvals=ApprovalLog(
            AzureTableApprovalStore(AzureDataTablesBackend(approvals_client)), clock),
        audit=AuditEmitter(sink, clock),
        clock=clock,
        workload_identity=identity,
        ensure_storage=ensure_storage,
        audit_reader=sink,
        runner_can_approve=(
            (lambda: False) if conn is not None and is_local_emulator(conn)
            else (lambda: can_write_table(approvals_client))
        ),
    )


def sqlite_services(args: argparse.Namespace, environ: Mapping[str, str]) -> Services:
    """The same stores as `table_services`, over one local SQLite file: no
    storage account, and no identity beyond the person at the machine."""
    from .sqlitestore import SqliteTableBackend
    from .tablekeys import decode_key_segment, encode_key_segment
    from .tablestore import (
        AzureTableApprovalStore,
        AzureTableAuditSink,
        AzureTableLedgerStore,
        AzureTableLockStore,
        AzureTableRunStore,
    )

    # Refused rather than ignored: the caller may think the state is in Azure.
    for flag, variable, value in (
        ("--table-endpoint", "ASTROMECH_TABLE_ENDPOINT", args.table_endpoint),
        ("--table-connection-string", "ASTROMECH_TABLE_CONNECTION_STRING",
         args.table_connection_string),
    ):
        if value:
            raise UsageError(
                f"--store sqlite cannot be used with {flag} (or {variable}): "
                "say where the state lives only once")
    if args.audit_store == "blob":
        raise UsageError(
            "--store sqlite cannot use --audit-store blob; use table (the "
            "default, in the SQLite file) or file")
    # argparse checks `choices` for the flag, not for the environment.
    if args.audit_store not in ("table", "file"):
        raise UsageError(
            "with --store sqlite, ASTROMECH_AUDIT_STORE must be table or file, "
            f"not {args.audit_store!r}")

    names = [args.table_name.lower(), args.approvals_table.lower()]
    if args.audit_store != "file":
        names.append(args.audit_table.lower())
    if len(set(names)) != len(names):
        raise UsageError(
            "state, approvals and audit each need a table of their own: "
            "--table-name, --approvals-table and --audit-table must all differ"
        )

    def make_backend(name: str) -> SqliteTableBackend:
        try:
            return SqliteTableBackend(args.sqlite_path, name)
        except ValueError as exc:
            raise UsageError(str(exc)) from exc

    backend = make_backend(args.table_name)
    approvals_backend = make_backend(args.approvals_table)
    tables = [backend]
    sink: AzureTableAuditSink | JsonLinesAuditSink
    audit_backend: SqliteTableBackend | None = None
    if args.audit_store == "file":
        sink = JsonLinesAuditSink(args.audit_file)
    else:
        audit_backend = make_backend(args.audit_table)
        tables.append(audit_backend)
        sink = AzureTableAuditSink(audit_backend)

    def recent_runs(runbook_id: str, most: int) -> list[str]:
        if audit_backend is None:
            return []
        keys = audit_backend.newest_partitions(encode_key_segment(f"{runbook_id}|"), most)
        return [decode_key_segment(key).partition("|")[2] for key in keys]

    def ensure_storage(*, approvals: bool = False) -> None:
        for table in [*tables[1:], approvals_backend] if approvals else tables:
            table.create_table()

    clock = SystemClock()
    return Services(
        lock_store=AzureTableLockStore(backend),
        ledger=OperationLedger(AzureTableLedgerStore(backend), clock),
        runs=RunLog(AzureTableRunStore(backend), clock),
        approvals=ApprovalLog(AzureTableApprovalStore(approvals_backend), clock),
        audit=AuditEmitter(sink, clock),
        clock=clock,
        workload_identity=(
            f"{args.workload_identity or getpass.getuser()} (local: not verified)"),
        ensure_storage=ensure_storage,
        audit_reader=sink,
        recent_runs=recent_runs,
        # One machine, one identity: runner and approver cannot be kept apart.
        runner_can_approve=lambda: False,
    )


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _connection_parts(connection_string: str) -> dict[str, str]:
    parts: dict[str, str] = {}
    for pair in connection_string.split(";"):
        name, sep, value = pair.partition("=")
        if sep:
            parts[name.strip().lower()] = value.strip()
    return parts


def _is_local(endpoint: str) -> bool:
    try:
        host = urllib.parse.urlsplit(endpoint).hostname or ""
    except ValueError:
        return False
    return host in _LOCAL_HOSTS


def is_local_emulator(connection_string: str) -> bool:
    """True if `connection_string` points at a storage emulator on this machine
    (Azurite). There every caller signs in with the same account key, so runner
    and approver cannot be kept apart."""
    parts = _connection_parts(connection_string)
    if parts.get("usedevelopmentstorage", "").lower() == "true":
        return True
    endpoint = parts.get("tableendpoint")
    return endpoint is not None and _is_local(endpoint)


def check_local_connection_string(connection_string: str, *, blob: bool) -> None:
    """Refuse a connection string that would send its account key off this machine.

    A connection string carries an account key, which is for a local emulator
    only (as in the PowerShell module's New-AstroContext). Every endpoint it
    names must be on this machine, it must name a TableEndpoint, and, when the
    audit goes to blobs (`blob`), a BlobEndpoint too: without one the storage
    SDK would work out the account's public Azure endpoint and send the key
    there. ``UseDevelopmentStorage=true`` is always local.

    Raises:
        UsageError: Saying which endpoint is the problem.
    """
    parts = _connection_parts(connection_string)
    if parts.get("usedevelopmentstorage", "").lower() == "true":
        return
    hint = ("a connection string is for a local emulator only; in Azure use "
            "--table-endpoint (or ASTROMECH_TABLE_ENDPOINT) and sign in with an identity")
    needed = ["tableendpoint"] + (["blobendpoint"] if blob else [])
    for name in needed:
        if not parts.get(name):
            label = "TableEndpoint" if name == "tableendpoint" else "BlobEndpoint"
            raise UsageError(
                f"{hint}. It must name {label}=http://127.0.0.1:... (without it the "
                "account's Azure endpoint would be used)")
    for name, value in parts.items():
        if name.endswith("endpoint") and value and not _is_local(value):
            raise UsageError(f"{hint}. {value} is not on this machine")


def _blob_sink(
    args: argparse.Namespace, conn: str | None, credential: Any
) -> AppendBlobAuditSink:
    from azure.storage.blob import BlobServiceClient

    from .blobaudit import AppendBlobAuditSink, AzureAppendBlobBackend

    if conn is not None:
        service = BlobServiceClient.from_connection_string(conn)
    else:
        endpoint = args.blob_endpoint or _blob_endpoint_from(args.table_endpoint)
        if not endpoint:
            raise UsageError(
                "say where the audit blobs live: --blob-endpoint "
                "(or ASTROMECH_BLOB_ENDPOINT), https://<account>.blob.core.windows.net"
            )
        service = BlobServiceClient(account_url=endpoint, credential=credential)
    container = service.get_container_client(args.audit_container)
    return AppendBlobAuditSink(
        AzureAppendBlobBackend(container),
        require_immutable=not args.audit_allow_mutable,
    )


def _blob_endpoint_from(table_endpoint: str | None) -> str | None:
    """The same account's blob endpoint, for the usual public-cloud host names."""
    if table_endpoint and ".table." in table_endpoint:
        return table_endpoint.replace(".table.", ".blob.", 1)
    return None


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def _escape_data(text: str) -> str:
    return text.replace("%", "%AZP25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(";", "%3B").replace("]", "%5D")


def _one_line(text: str) -> str:
    """A formatting command (``##[section]``...) is one line: fold the rest in."""
    return " ".join(text.split())



class Output:
    """Writes human lines, plus Azure DevOps logging commands when enabled."""

    def __init__(self, stream: IO[str], *, azure_devops: bool, quiet: bool) -> None:
        self._stream = stream
        self._ado = azure_devops
        self._quiet = quiet  # --json: nothing but the JSON document
        # Commands a message may name that wouldn't find a set's run -> ones that do.
        self.rewrites: dict[str, str] = {}

    def reworded(self, text: str) -> str:
        for old, new in self.rewrites.items():
            text = text.replace(old, new)
        return text

    def _write(self, text: str) -> None:
        # Flushed every time: a pipeline captures stdout through a pipe, which
        # Python would otherwise buffer until the run ends.
        print(text, file=self._stream, flush=True)

    def line(self, text: str = "") -> None:
        if not self._quiet:
            self._write(self.reworded(text))

    def group(self, title: str) -> None:
        if self._ado and not self._quiet:
            self._write(f"##[group]{title}")
        else:
            self.line(title)

    def end_group(self) -> None:
        if self._ado and not self._quiet:
            self._write("##[endgroup]")

    def issue(self, kind: str, text: str) -> None:
        if self._quiet:
            return
        text = self.reworded(text)
        if self._ado:
            self._write(f"##vso[task.logissue type={kind}]{_escape_data(text)}")
        else:
            self._write(f"{kind.upper()}: {text}")

    def variable(self, name: str, value: str) -> None:
        if self._ado and not self._quiet:
            self._write(
                f"##vso[task.setvariable variable={_escape_property(name)};"
                f"isOutput=true]{_escape_data(value)}"
            )

    def document(self, payload: Mapping[str, Any]) -> None:
        self._write(json.dumps(payload, indent=2, sort_keys=True))

    # -- live progress, while `run` goes -------------------------------- #

    def _mark(self, kind: str, text: str) -> None:
        """A line Azure DevOps colours (section, warning, error); plain otherwise.

        These are formatting commands, not ``task.logissue``: the run summary
        still gets one issue, from the end of the run, not one per stage."""
        if self._ado:
            self._write(f"##[{kind}]{_one_line(text)}")
        else:
            self._write(text)

    def _progress(self, event: StageEvent) -> None:
        if self._ado:
            percent = event.finished * 100 // max(event.total, 1)
            self._write(f"##vso[task.setprogress value={percent};]"
                        f"{event.finished} of {event.total} stages done")

    def stage_event(self, event: StageEvent) -> None:
        """Say what just happened to a stage. The Runner's progress callback."""
        if self._quiet:
            return
        name = f"Stage {event.number} of {event.total}: {event.stage.value}"
        took = f" in {format_duration(event.seconds)}" if event.seconds is not None else ""
        after = (f" after {format_duration(event.seconds)}"
                 if event.seconds is not None else "")
        why = f": {event.message}" if event.message else ""
        kind = event.kind
        if kind is StageEventKind.STARTED:
            # The stage's own output (a script's lines) lands inside the group.
            if self._ado:
                self._write(f"##[group]{name}")
            else:
                self._write(f"{name} started")
            return
        if event.seconds is not None:
            self.end_group()  # close the group STARTED opened
        if kind is StageEventKind.COMPLETED:
            self._mark("section", f"{name} done{took}")
            self._progress(event)
        elif kind is StageEventKind.SKIPPED:
            self._write(f"{name} already done on an earlier run, skipped")
            self._progress(event)
        elif kind is StageEventKind.WAITING:
            self._mark("warning", f"{name} is waiting for approval")
        elif kind is StageEventKind.PAUSED:
            self._write(f"{name} not started{why}")
        elif kind is StageEventKind.FAILED:
            self._mark("error", f"{name} failed{after}{why}")
        else:
            self._mark("error", f"{name} stopped{after}, outcome unknown{why}")


# --------------------------------------------------------------------------- #
# Loading a runbook
# --------------------------------------------------------------------------- #


def load_runbook(spec: str) -> Runbook:
    """Import ``package.module:name``. `name` is a `Runbook`, or a function with
    no arguments that returns one. The current directory is searched first."""
    if not spec:
        raise UsageError("say which runbook: --runbook package.module:name "
                         "(or ASTROMECH_RUNBOOK)")
    module_name, sep, attr = spec.partition(":")
    if not sep or not module_name or not attr:
        raise UsageError(f"--runbook must look like package.module:name, got {spec!r}")
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise UsageError(f"cannot import runbook module {module_name!r}: {exc}") from exc
    try:
        target = getattr(module, attr)
    except AttributeError as exc:
        raise UsageError(f"module {module_name!r} has no {attr!r}") from exc
    if not isinstance(target, Runbook) and callable(target):
        target = target()
    if not isinstance(target, Runbook):
        raise UsageError(f"{spec!r} is not an astromech Runbook")
    try:
        target.add_sources(module)  # the named module is part of the runbook
    except RuntimeError:
        pass  # this process already fingerprinted it
    try:
        target.version
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot fingerprint runbook {spec!r}: {exc}") from exc
    return target


# --------------------------------------------------------------------------- #
# The runbook version pin
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Pin:
    """How a run's pin compares with the runbook as it is now.

    `state` is ``ok``, ``unpinned`` (a run from before pins; the next run sets
    it), ``accepted`` (changed, and an approver's repin is waiting for the next
    run) or ``changed`` (changed, nothing accepts it).
    """

    state: str
    message: str | None
    payload: dict[str, Any]


def _pin(svc: Services, run: RunRecord, runbook: Runbook) -> _Pin:
    current = runbook.version
    pinned = run.runbook_version
    message: str | None = None
    if pinned is None:
        state = "unpinned"
    elif pinned == current.fingerprint:
        state = "ok"
    else:
        accepted = svc.approvals.find_repin(
            run.runbook_id, run.run_id, pinned, current.fingerprint)
        if accepted is not None:
            state = "accepted"
            message = (
                f"the runbook changed since run {run.run_id} began, and "
                f"{accepted.approved_by} accepted the change ({accepted.reason}); "
                "the next run continues on the new code"
            )
        else:
            state = "changed"
            message = describe_change(
                runbook_id=run.runbook_id, run_id=run.run_id,
                pinned_fingerprint=pinned, pinned_label=run.runbook_label,
                pinned_sources=run.runbook_sources, current=current,
            )
    return _Pin(state, message, {
        "state": state,
        "pinned": pinned,
        "pinned_label": run.runbook_label,
        "current": current.fingerprint,
        "current_label": current.label,
    })


def _note_pin(out: Output, run: RunRecord, pin: _Pin) -> None:
    """For the read-only commands: say so if the runbook is not the run's code."""
    if pin.message is None or run.state is RunState.SUCCEEDED:
        return
    if pin.state == "changed":
        out.issue("warning", pin.message.replace("Nothing was done. ", ""))
    else:
        out.line(pin.message[0].upper() + pin.message[1:] + ".")


def _refuse_changed(
    out: Output, command: str, run: RunRecord, pin: _Pin, stage: str | None
) -> _Result:
    """For approve and reopen: do nothing on a run whose runbook changed."""
    message = pin.message or "the runbook changed since the run began"
    out.issue("error", message)
    return _Result(EXIT_RUNBOOK_CHANGED, {
        "command": command, "runbook_id": run.runbook_id, "run_id": run.run_id,
        "resource_id": run.resource_id,
        "outcome": RunOutcome.RUNBOOK_CHANGED.value, "stage": stage,
        "message": message, "runbook_version": pin.payload,
    })


# --------------------------------------------------------------------------- #
# Building the result
# --------------------------------------------------------------------------- #


def _stage_rows(
    runbook: Runbook, run: RunRecord | None, svc: Services | None
) -> list[dict[str, Any]]:
    approvals: Mapping[str, Approval] = {}
    if run is not None and svc is not None:
        approvals = svc.approvals.get(run.runbook_id, run.run_id)
    rows: list[dict[str, Any]] = []
    for stage in runbook.definition:
        row: dict[str, Any] = {
            "id": stage.value,
            "reversibility": stage.reversibility.value,
            "gated": stage.gated,
        }
        if stage.gated and isinstance(runbook.handler(stage), AsksIfNeeded):
            row["asks_if_needed"] = True
        if stage.light:
            row |= {"light": stage.light, "light_says": stage.light_says}
        if run is not None and svc is not None:
            record = svc.ledger.lookup(run.runbook_id, run.run_id, stage, run.resource_id)
            row["state"] = record.state.value if record else "not-started"
            row["last_error"] = record.last_error if record else None
            row["post_condition"] = record.post_condition if record else None
            approval = approvals.get(stage.value)
            row["approved_by"] = approval.approved_by if approval else None
            row["approval_reference"] = approval.reference if approval else None
        rows.append(row)
    return rows


def _run_row(run: RunRecord, svc: Services) -> dict[str, Any]:
    approvals = svc.approvals.get(run.runbook_id, run.run_id)
    return {
        "runbook_id": run.runbook_id,
        "run_id": run.run_id,
        "resource_id": run.resource_id,
        "started_by": run.started_by,
        "state": run.state.value,
        "current_stage": run.current_stage,
        "last_error": run.last_error,
        "parameters": dict(run.parameters),
        "runbook_version": run.runbook_version,
        "runbook_label": run.runbook_label,
        "approvals": {
            stage: {
                "approved_by": a.approved_by,
                "reference": a.reference,
                "approved_at": a.approved_at.isoformat() if a.approved_at else None,
            }
            for stage, a in approvals.items()
        },
        "pause_asked_by": run.pause_asked_by,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
    }


def _stage_glyph(row: Mapping[str, Any]) -> str:
    return {
        "completed": "done",
        "failed": "FAILED",
        "in-progress": "in progress",
        "intended": "about to start",
        "not-started": "not started",
    }.get(str(row.get("state")), str(row.get("state")))


def _print_stages(out: Output, rows: Sequence[Mapping[str, Any]]) -> None:
    for number, row in enumerate(rows, start=1):
        flags = [str(row["reversibility"])]
        if row["gated"]:
            flags.append("may need approval" if row.get("asks_if_needed") else "needs approval")
        line = f"  {number}. {row['id']} ({', '.join(flags)})"
        if "state" in row:
            line += f": {_stage_glyph(row)}"
            if row.get("approved_by"):
                line += f", approved by {row['approved_by']}"
            if row.get("last_error"):
                line += f" [{row['last_error']}]"
        out.line(line)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


@dataclass
class _Result:
    exit_code: int
    payload: dict[str, Any]


def _finish(out: Output, args: argparse.Namespace, result: _Result) -> int:
    payload = result.payload
    payload["exit_code"] = result.exit_code
    out.variable("outcome", str(payload.get("outcome", "")))
    out.variable("exitCode", str(result.exit_code))
    out.variable("stage", str(payload.get("stage") or ""))
    out.variable("runId", str(payload.get("run_id") or ""))
    if "runbook" in payload:  # a runbook set
        out.variable("runbook", str(payload["runbook"]))
        out.variable("runbookRunId", str(payload.get("runbook_run_id") or ""))
    if payload.get("message"):
        payload["message"] = out.reworded(str(payload["message"]))
    if args.result_file:
        with open(args.result_file, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
    if args.json:
        out.document(payload)
    return result.exit_code


def _require_run(services: Services, runbook: Runbook, run_id: str) -> RunRecord:
    run = services.runs.get(runbook.runbook_id, run_id)
    if run is None:
        raise UsageError(f"no run {run_id!r} of runbook {runbook.runbook_id!r}")
    return run


def _parse_parameters(args: argparse.Namespace, *, strict: bool) -> dict[str, str]:
    """The parameters given. Later ones win, unless `strict`: then two different
    values for one name are refused."""
    parameters: dict[str, str] = {}
    clashes: dict[str, None] = {}  # an ordered set

    def merge(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for key, value in pairs:
            if key in found and found[key] != value:
                clashes[key] = None
            found[key] = value
        return found

    if args.parameters_file:
        try:
            with open(args.parameters_file, encoding="utf-8") as handle:
                raw = json.load(handle, object_pairs_hook=merge)
        except (OSError, ValueError) as exc:
            raise UsageError(f"cannot read --parameters-file: {exc}") from exc
        if not isinstance(raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
        ):
            raise UsageError("--parameters-file must hold a JSON object of string values")
        parameters.update(raw)
    given = list(args.parameter or ())
    if args.models:
        given.append(f"models={args.models}")
    for item in given:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise UsageError(f"--parameter must look like key=value, got {item!r}")
        if key in parameters and parameters[key] != value:
            clashes[key] = None
        parameters[key] = value
    if strict and clashes:
        raise UsageError(
            f"parameter(s) {', '.join(clashes)} given two different values; "
            "give each one once")
    return parameters


def cmd_plan(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    payload: dict[str, Any] = {
        "command": "plan", "runbook_id": runbook.runbook_id, "outcome": "plan",
    }
    run: RunRecord | None = None
    svc: Services | None = None
    if args.run_id:
        svc = services()
        run = _require_run(svc, runbook, args.run_id)
        payload["run_id"] = run.run_id
        payload["run"] = _run_row(run, svc)
    rows = _stage_rows(runbook, run, svc)
    payload["stages"] = rows
    if run is not None:
        upcoming = next((r for r in rows if r["state"] != "completed"), None)
        payload["stage"] = upcoming["id"] if upcoming else None
        out.line(f"Runbook {runbook.runbook_id}, run {run.run_id} on {run.resource_id}:")
    else:
        version = runbook.version
        payload["runbook_version"] = {
            "current": version.fingerprint, "current_label": version.label,
        }
        out.line(f"Runbook {runbook.runbook_id}: {len(rows)} stage(s), in order:")
    _print_stages(out, rows)
    gated = [r["id"] for r in rows if r["gated"] and not r.get("asks_if_needed")]
    if gated and run is None:
        out.line(f"A run stops before {', '.join(gated)} until it is approved.")
    if runbook.declares_parameters:
        payload["parameters"] = [
            {"name": d.name, "description": d.description,
             "required": bool(d.required), "default": d.default,
             **({"choices": [choice.value for choice in d.choices]} if d.choices else {})}
            for d in runbook.parameters
        ]
        out.line("Parameters:" if runbook.parameters else "Parameters: none")
        for d in runbook.parameters:
            notes = "required" if d.required else "optional"
            if d.default is not None:
                notes += f', default "{d.default}"'
            out.line(f"  {d.name} ({notes}): {d.description}")
            for choice in d.choices:
                out.line(f"    {choice.value}: {choice.description}")
    if run is not None and svc is not None:
        pin = _pin(svc, run, runbook)
        payload["runbook_version"] = pin.payload
        _note_pin(out, run, pin)
    else:
        version = runbook.version
        out.line("Runbook version: "
                 f"{describe_version(version.fingerprint, version.label)}")
    return _Result(0, payload)


def cmd_run(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    if not args.run_id:
        raise UsageError("say which run: --run-id (defaults to BUILD_BUILDID in a pipeline)")
    if not args.resource:
        raise UsageError("say what the run acts on: --resource (or ASTROMECH_RESOURCE)")
    parameters = _parse_parameters(args, strict=runbook.declares_parameters)
    svc = services()
    try:  # before anything is created or written
        check_parameters(runbook, args.run_id, parameters, runs=svc.runs, approvals=svc.approvals)
    except ParameterError as exc:
        raise UsageError(str(exc)) from exc
    svc.ensure_storage()
    _check_runner_cannot_approve(args, svc, out)
    _warn_if_audit_editable(args, out)
    runner = Runner(
        lock=svc.lock, ledger=svc.ledger, runs=svc.runs, approvals=svc.approvals,
        audit=svc.audit, audit_reader=svc.audit_reader,
        clock=svc.clock, workload_identity=svc.workload_identity,
        lease_ttl=timedelta(seconds=args.lease_ttl),
        progress=out.stage_event,
    )
    try:
        result = runner.run(
            runbook, run_id=args.run_id, resource_id=args.resource,
            started_by=args.started_by, parameters=parameters, trip=args.trip,
        )
    except (ParameterError, RunMismatchError) as exc:
        raise UsageError(str(exc)) from exc

    payload: dict[str, Any] = {
        "command": "run",
        "runbook_id": runbook.runbook_id,
        "run_id": args.run_id,
        "resource_id": args.resource,
        "outcome": result.outcome.value,
        "stage": result.stage,
        "message": result.message,
        "run": _run_row(result.run, svc) if result.run else None,
        "stages": _stage_rows(runbook, result.run, svc),
    }
    if result.run is not None:
        payload["runbook_version"] = _pin(svc, result.run, runbook).payload
    out.group(f"Run {args.run_id} of {runbook.runbook_id}: {result.outcome.value}")
    _print_stages(out, payload["stages"])
    out.end_group()
    _report_outcome(out, result.outcome, result.stage, result.message, args.run_id)
    if result.outcome is RunOutcome.FAILED:
        _say_what_next(out, payload["stages"], result.stage, args.run_id)
    code = result.outcome.exit_code
    if result.outcome is RunOutcome.WAITING_FOR_APPROVAL and args.wait_ok:
        code = 0
    return _Result(code, payload)


def _warn_if_audit_editable(args: argparse.Namespace, out: Output) -> None:
    """Say so when the audit trail goes somewhere it can be edited."""
    if args.audit_store == "blob":
        return
    if args.store == "sqlite":
        path = args.audit_file if args.audit_store == "file" else args.sqlite_path
        message = f"anyone who can change {path} can also change the run's history."
    else:
        where = "a local file" if args.audit_store == "file" else "an Azure Table"
        message = (
            f"the audit trail goes to {where} (--audit-store {args.audit_store}), "
            "where anyone who can write to it, this run's identity included, can "
            "edit it. The hash chain shows a careless edit, not one that recomputes "
            "every hash. For a trail nobody can change, use the default "
            "--audit-store blob with a retention policy on the container."
        )
    out.issue("warning", message)


def _check_runner_cannot_approve(
    args: argparse.Namespace, svc: Services, out: Output
) -> None:
    """Refuse to run if this identity can write approvals: it could approve
    its own gates. `--allow-self-approval` turns the refusal into a warning."""
    if not svc.runner_can_approve():
        return
    problem = (
        f"the identity running this ({svc.workload_identity}) can write to the "
        f"approvals table {args.approvals_table!r}, so a run could approve its "
        "own gates"
    )
    if args.allow_self_approval:
        out.issue("warning", f"{problem}. Running anyway (--allow-self-approval).")
        return
    raise UsageError(
        f"{problem}. Give it Storage Table Data Reader on that one table and no "
        "Table role on the whole account, so only the approver identity can "
        "write approvals (docs/core-spine-components.md, \"Approvals\"). For a "
        "trial, --allow-self-approval (ASTROMECH_ALLOW_SELF_APPROVAL=true) runs "
        "anyway."
    )


def _report_outcome(
    out: Output, outcome: RunOutcome, stage: str | None, message: str | None,
    run_id: str, approve: str | None = None,
) -> None:
    at = f" at stage {stage}" if stage else ""
    approve = approve or f"astromech approve --run-id {run_id} --stage {stage}"
    if outcome is RunOutcome.SUCCEEDED:
        out.line(f"Run {run_id} is done.")
    elif outcome is RunOutcome.WAITING_FOR_APPROVAL:
        out.issue("warning", f"Run {run_id} is waiting for approval{at}. "
                  f"Approve it with: {approve}")
    elif outcome is RunOutcome.BUSY:
        out.issue("warning", f"Run {run_id} did nothing: {message or 'resource busy'}")
    elif outcome is RunOutcome.PAUSED:
        # Not an error: Azure is still working on a step. Running the same
        # command again carries on waiting.
        out.issue("warning", f"Run {run_id} is paused{at}: "
                  f"{message or 'Azure is still working; run it again to keep waiting'}")
    elif outcome is RunOutcome.RUNBOOK_CHANGED:
        out.issue("error", f"Run {run_id} did nothing: "
                  f"{message or 'the runbook changed since the run began'}")
    elif outcome is RunOutcome.FAILED:
        out.issue("error", f"Run {run_id} failed{at}: {message or 'no reason recorded'}")
    else:
        out.issue("error", f"Run {run_id} needs a look{at}: "
                  f"{message or 'no reason recorded'}")


def _say_what_next(
    out: Output, stages: Sequence[Mapping[str, Any]], stage: str | None, run_id: str
) -> None:
    """After a failure: whether to run again, or to reopen the stage first."""
    row = next((row for row in stages if row["id"] == stage), None)
    if row is None:
        return
    if row["state"] in (OperationState.INTENDED.value, "not-started"):
        out.line("Fix the cause, then run the same run id again.")
    elif row["state"] == OperationState.FAILED.value:
        out.line(f"{describe_failed(row)} Once it's reopened, run the same run id again. "
                 f"Reopen it with: {_reopen_hint(run_id)}{stage} --by <your name> --reason <why>")


def _reopen_hint(run_id: str) -> str:
    return f"astromech reopen --run-id {run_id} --stage "


def cmd_status(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    if not args.run_id:
        raise UsageError("say which run: --run-id")
    svc = services()
    run = _require_run(svc, runbook, args.run_id)
    message = run.last_error
    if run.state is RunState.RUNNING:
        if svc.lease_held(run.resource_id):
            outcome, code = RunOutcome.BUSY.value, 4
            message = "a worker is running it now"
        else:
            outcome, code = RunOutcome.INDETERMINATE.value, 3
            message = ("the run is marked running but no worker holds the lease: the "
                       "worker probably stopped part way. Re-run the same run id to "
                       "resume it")
    else:
        outcome, code = _RUN_STATE_CODES[run.state]
        if run.state is RunState.PAUSED:
            message = describe_pause(run)
    rows = _stage_rows(runbook, run, svc)
    pin = _pin(svc, run, runbook)
    payload: dict[str, Any] = {
        "command": "status",
        "runbook_version": pin.payload,
        "runbook_id": runbook.runbook_id,
        "run_id": run.run_id,
        "resource_id": run.resource_id,
        "outcome": outcome,
        "stage": run.current_stage,
        "message": message,
        "run": _run_row(run, svc),
        "stages": rows,
    }
    out.line(f"Run {run.run_id} of {runbook.runbook_id} on {run.resource_id}: {outcome}")
    _print_stages(out, rows)
    if run.state is RunState.WAITING_FOR_APPROVAL and pin.state != "changed":
        _show_for_approval(out, runbook, run, svc.audit_reader, payload)
    if message:
        out.issue("error" if code in (1, 3) else "warning", message)
    if run.state is RunState.FAILED and pin.state != "changed":  # reopen would refuse
        _say_what_next(out, rows, run.current_stage, run.run_id)
    _note_pin(out, run, pin)
    return _Result(code, payload)


def _show_for_approval(
    out: Output, runbook: Runbook, run: RunRecord, reader: AuditReader | None,
    payload: dict[str, Any],
) -> None:
    """Add what the waiting stage has to read before a yes, if it has anything."""
    text = problem = None
    try:
        stage = runbook.definition.stage(str(run.current_stage))
        text = read_for_approval(runbook, run, stage, reader)
    except PreIssuanceFailure as exc:  # the runbook says why not, in its own words
        problem = str(exc)
        out.issue("warning", problem)
    except Exception as exc:  # the runbook's own code: a file it can't find, say
        problem = f"what you would be approving can't be shown: {exc}"
        out.issue("warning", problem)
    if text is not None:
        out.line("What you would be approving:")
        out.line(text)
    payload["for_approval"] = {"text": text, "problem": problem}


def cmd_pause(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    """Ask a run that is going to stop before its next stage. The stage it is on
    always finishes."""
    if not args.run_id:
        raise UsageError("say which run: --run-id")
    if not args.by:
        raise UsageError("say who is asking: --by")
    svc = services()
    run = _require_run(svc, runbook, args.run_id)
    if run.state is not RunState.RUNNING or not svc.lease_held(run.resource_id):
        raise UsageError(f"run {run.run_id} is not going, so there is nothing to pause")
    run = svc.runs.ask_pause(run.runbook_id, run.run_id, None if args.cancel else args.by)
    out.line(f"Run {run.run_id} will not pause." if args.cancel else
             f"Run {run.run_id} will pause before its next stage. If this is the "
             "last one, it finishes.")
    return _Result(0, {
        "command": "pause", "runbook_id": runbook.runbook_id, "run_id": run.run_id,
        "resource_id": run.resource_id, "stage": run.current_stage,
        "outcome": "pause-cancelled" if args.cancel else "pause-asked",
        "run": _run_row(run, svc),
    })


def _check_distinct_approver(approved_by: str, started_by: str | None) -> None:
    """Refuse an approval given only by the person who started the run.

    `approved_by` may name several people, separated by commas (the samples
    join every approver found). One of them who is not the starter is enough.
    Names are compared ignoring case, so both must be in the same form (both
    logins, or both email addresses)."""
    starter = (started_by or "").strip().casefold()
    if not starter:
        raise UsageError(
            "--require-distinct-approver: the run does not say who started it, "
            "so the approver cannot be checked against them")
    approvers = {a.strip().casefold() for a in approved_by.split(",") if a.strip()}
    if approvers <= {starter}:
        raise UsageError(
            f"--require-distinct-approver: {approved_by.strip()} started this run "
            "and cannot also approve it; someone else must")


def cmd_approve(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    """Record who approved a gated stage. Astromech takes the caller's word for
    `--by`: the guarantee is that only an identity allowed to write approvals can
    call this. `--evidence` points at the caller's own record of the approval."""
    if not args.run_id:
        raise UsageError("say which run: --run-id")
    if not args.approved_by or not args.approved_by.strip():
        raise UsageError("say who approved: --by")
    svc = services()
    if args.store == "sqlite":
        _require_run(svc, runbook, args.run_id)  # ensure_storage would create the file
    svc.ensure_storage(approvals=True)
    run = _require_run(svc, runbook, args.run_id)
    if args.require_distinct_approver:
        _check_distinct_approver(args.approved_by, run.started_by)
    # An approval is for the code the approver saw. If the runbook has changed
    # since the run began, that is not this code.
    pin = _pin(svc, run, runbook)
    if pin.state == "changed":
        return _refuse_changed(out, "approve", run, pin, args.stage)
    try:
        stage = runbook.definition.stage(args.stage)
        recorded = svc.approvals.record(
            runbook.definition, args.run_id,
            Approval(stage.value, approved_by=args.approved_by.strip(),
                     reference=args.evidence or ""),
        )
    except (UnknownStageError, ValueError) as exc:
        raise UsageError(str(exc)) from exc
    approval = recorded.approval
    payload: dict[str, Any] = {
        "command": "approve",
        "runbook_id": runbook.runbook_id,
        "run_id": run.run_id,
        "resource_id": run.resource_id,
        "outcome": "approved" if recorded.created else "already-approved",
        "stage": stage.value,
        "approved_by": approval.approved_by,
        "evidence": approval.reference,
    }
    if not recorded.created:
        out.line(f"Stage {stage.value} of run {run.run_id} was already approved by "
                 f"{approval.approved_by}; that approval stands. Run it again to "
                 "continue.")
        return _Result(0, payload)
    # If this write fails the approval still stands, and the next `run` writes
    # the missing audit record before it goes on.
    _audit(svc, run, stage, "approval-recorded", human=approval.approved_by,
           approval_ref=approval.reference)
    out.line(f"Stage {stage.value} of run {run.run_id} approved by "
             f"{approval.approved_by}. Run it again to continue.")
    payload["run"] = _run_row(run, svc)
    return _Result(0, payload)


def cmd_reopen(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    if not args.run_id:
        raise UsageError("say which run: --run-id")
    if not args.reason:
        raise UsageError("say why: --reason (it goes in the audit trail)")
    if not args.by:
        raise UsageError("say who is reopening it: --by")
    svc = services()
    if args.store == "sqlite":
        _require_run(svc, runbook, args.run_id)  # ensure_storage would create the file
    svc.ensure_storage()
    run = _require_run(svc, runbook, args.run_id)
    pin = _pin(svc, run, runbook)
    if pin.state == "changed":
        return _refuse_changed(out, "reopen", run, pin, args.stage)
    try:
        stage = runbook.definition.stage(args.stage)
    except UnknownStageError as exc:
        raise UsageError(str(exc)) from exc
    record = svc.ledger.lookup(run.runbook_id, run.run_id, stage, run.resource_id)
    if record is None or record.state not in (
        OperationState.IN_PROGRESS, OperationState.FAILED
    ):
        state = record.state.value if record else "not started"
        raise UsageError(f"stage {stage.value} is {state}; only a stage that is in "
                         "progress or failed can be reopened")
    if stage.irreversible and not args.confirm_irreversible:
        raise UsageError(
            f"stage {stage.value} is {stage.reversibility.value}: reopening it lets "
            "the next run do it again. Check the resource first, then repeat with "
            "--confirm-irreversible"
        )
    try:
        lease = svc.lock.acquire(run.resource_id, timedelta(seconds=args.lease_ttl))
    except LockConflictError as exc:
        out.issue("warning", f"Nothing reopened: {exc}")
        return _Result(4, {
            "command": "reopen", "runbook_id": runbook.runbook_id,
            "run_id": run.run_id, "outcome": RunOutcome.BUSY.value,
            "stage": stage.value, "message": str(exc),
        })
    try:
        reason = f"reopened by {args.by}: {args.reason}"
        reopened = svc.ledger.reopen(record, fencing_token=lease.token, reason=reason)
        note = (f"stage {stage.value} was reopened by {args.by} ({args.reason}); "
                "run the same run id again to continue")
        run = svc.runs.set_state(
            run.runbook_id, run.run_id, fencing_token=lease.token,
            state=RunState.INDETERMINATE, current_stage=stage.value, last_error=note,
        )
        _audit(svc, run, stage, "stage-reopened", human=args.by,
               fencing_token=lease.token, before_state=record.state.value,
               after_state=reason, ledger_ref=reopened.key)
    finally:
        try:
            svc.lock.release(lease)
        except Exception:  # the lease simply runs out; never mask the real result
            _log.warning("could not release the lease on %s", run.resource_id)
    out.line(f"Stage {stage.value} of run {run.run_id} reopened. Run it again to continue.")
    return _Result(0, {
        "command": "reopen",
        "runbook_id": runbook.runbook_id,
        "run_id": run.run_id,
        "resource_id": run.resource_id,
        "outcome": "reopened",
        "stage": stage.value,
        "run": _run_row(run, svc),
        "stages": _stage_rows(runbook, run, svc),
    })


def cmd_repin(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    """Accept that the runbook's code changed since a run began. Like `approve`,
    this writes only to the approvals table and the audit trail; the next `run`
    moves the pin. It accepts exactly one change: from the code the run is
    pinned to, to the code this command was run with."""
    if not args.run_id:
        raise UsageError("say which run: --run-id")
    if not args.approved_by or not args.approved_by.strip():
        raise UsageError("say who accepts the change: --by")
    if not args.reason or not args.reason.strip():
        raise UsageError("say why: --reason (it goes in the audit trail)")
    svc = services()
    if args.store == "sqlite":
        _require_run(svc, runbook, args.run_id)  # ensure_storage would create the file
    svc.ensure_storage(approvals=True)
    run = _require_run(svc, runbook, args.run_id)
    current = runbook.version
    pinned = run.runbook_version
    payload: dict[str, Any] = {
        "command": "repin",
        "runbook_id": runbook.runbook_id,
        "run_id": run.run_id,
        "resource_id": run.resource_id,
        "stage": run.current_stage,
    }
    if run.state is RunState.SUCCEEDED:
        raise UsageError(f"run {run.run_id} is finished; there is nothing to continue")
    if pinned is None:
        raise UsageError(
            f"run {run.run_id} has no runbook version yet (it began before "
            "versions were recorded); run it again and it takes this one")
    if pinned == current.fingerprint:
        out.line(f"Run {run.run_id} began with this code; there is nothing to accept.")
        payload["outcome"] = "not-needed"
        payload["runbook_version"] = _pin(svc, run, runbook).payload
        return _Result(0, payload)
    try:
        recorded = svc.approvals.record_repin(
            run.runbook_id, run.run_id,
            Repin(pinned, current.fingerprint, approved_by=args.approved_by.strip(),
                  reason=args.reason.strip()),
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    repin = recorded.repin
    payload.update({
        "outcome": "repinned" if recorded.created else "already-repinned",
        "approved_by": repin.approved_by,
        "reason": repin.reason,
        "changes": changed_sources(run.runbook_sources, current),
        "runbook_version": _pin(svc, run, runbook).payload,
    })
    before = describe_version(pinned, run.runbook_label)
    after = describe_version(current.fingerprint, current.label)
    if not recorded.created:
        out.line(f"The change from {before} to {after} was already accepted for run "
                 f"{run.run_id} by {repin.approved_by}; that stands. Run it again "
                 "to continue.")
        return _Result(0, payload)
    # If this write fails the repin still stands, and the next `run` writes the
    # missing audit record before it goes on.
    _audit(svc, run, None, "runbook-repin-recorded", human=repin.approved_by,
           approval_ref=repin.reason, before_state=pinned,
           after_state=current.fingerprint, ledger_ref=f"{run.key}|{repin.key}")
    out.line(f"Run {run.run_id} may continue on the changed runbook ({before} to "
             f"{after}), accepted by {repin.approved_by}.")
    for change in payload["changes"]:
        out.line(f"  {change}")
    out.line("Run it again to continue.")
    return _Result(0, payload)


def _audit_line(row: StoredAuditRecord) -> str:
    p = row.payload
    who = p.get("human_identity") or p.get("workload_identity") or "?"
    stage = f" [{p['stage']}]" if p.get("stage") else ""
    return f"  {row.sequence}. {p.get('emitted_at', '?')} {p.get('action', '?')}{stage} by {who}"


def cmd_audit(
    args: argparse.Namespace, runbook: Runbook, services: Callable[[], Services],
    out: Output,
) -> _Result:
    if not args.run_id:
        raise UsageError("say which run: --run-id")
    svc = services()
    if svc.audit_reader is None:
        raise UsageError("this audit store cannot be read back")
    rows = svc.audit_reader.read_run(runbook.runbook_id, args.run_id)
    report = verify_chain(rows, runbook_id=runbook.runbook_id, run_id=args.run_id)
    payload: dict[str, Any] = {
        "command": "audit",
        "runbook_id": runbook.runbook_id,
        "run_id": args.run_id,
        "outcome": "intact" if report.ok and report.count else (
            "empty" if not report.count else "broken"),
        "count": report.count,
        "head_hash": report.head_hash,
        "gaps": list(report.gaps),
        "problems": list(report.problems),
        "records": [dict(r.payload, prev_hash=r.prev_hash, hash=r.record_hash)
                    for r in rows],
    }
    if not report.count:
        out.issue("warning", f"No audit records for run {args.run_id} of "
                  f"{runbook.runbook_id}.")
        return _Result(1, payload)
    out.line(f"Audit trail for run {args.run_id} of {runbook.runbook_id}: "
             f"{report.count} record(s)")
    for row in rows:
        out.line(_audit_line(row))
    if report.ok:
        out.line(f"Hash chain intact. Last hash: {report.head_hash}")
        out.variable("auditHeadHash", report.head_hash or "")
        return _Result(0, payload)
    if report.gaps:
        out.issue("error", "Missing sequence numbers: "
                  + ", ".join(str(g) for g in report.gaps))
    for problem in report.problems:
        out.issue("error", problem)
    return _Result(1, payload)


def _audit(
    svc: Services, run: RunRecord, stage: Stage | None, action: str, *, human: str,
    approval_ref: str = "", fencing_token: int | None = None,
    before_state: str | None = None, after_state: str | None = None,
    ledger_ref: str | None = None,
) -> None:
    svc.audit.emit(
        runbook_id=run.runbook_id, run_id=run.run_id, stage=stage, action=action,
        request_claims=json.dumps(
            {"resource_id": run.resource_id, "parameters": dict(run.parameters),
             "runbook_version": run.runbook_version,
             "astromech_version": __version__},
            sort_keys=True,
        ),
        human_identity=human, workload_identity=svc.workload_identity,
        approval_ref=approval_ref,
        fencing_token=run.fencing_token if fencing_token is None else fencing_token,
        before_state=before_state, after_state=after_state, rpo_snapshot=None,
        artifact_digests=(), native_exit_codes=(),
        ledger_ref=ledger_ref or run.key,
    )


# The panel's usual port, so its address stays the same. IANA has given it to
# nobody, and it is below the ports Windows (49152 up) and Linux (32768 up) lend out.
_PANEL_PORT = 32187


def cmd_ui(
    args: argparse.Namespace, services: Callable[[], Services], out: Output,
) -> _Result:
    """The panel. It runs this same command line for `run`, `pause` and `approve`."""
    import webbrowser

    from .panel import Board, Book, Refused, icon, serve  # only this needs a web server
    from .panel.browsers import FILE_NAME, Browsers

    if args.store != "sqlite":
        raise UsageError("the panel only works with --store sqlite for now")
    browsers = Browsers(Path(os.path.abspath(args.sqlite_path)).parent / FILE_NAME)
    if args.forget_browsers:
        try:
            browsers.forget_all()
        except OSError as exc:
            raise UsageError(f"the browsers could not be forgotten: {exc}") from exc
        out.line("Every remembered browser is forgotten")
        return _Result(0, {"command": "ui", "outcome": "browsers-forgotten"})
    if args.stop or args.from_icon:
        return _panel_without_terminal(args, browsers, out)
    given = _parse_parameters(args, strict=True)
    if args.runbook and args.set:
        raise UsageError("give --runbook or --set, not both")
    if args.run_id and not args.runbook:
        raise UsageError("--run-id opens a run of one runbook, so say which: --runbook")
    if args.run_id and given:
        raise UsageError("a run keeps the parameters it began with: leave --parameter off "
                         "to open a run with --run-id")
    if args.log_folder is not None and not args.log_folder.is_dir():
        raise UsageError(f"there is no folder {args.log_folder} for --log-folder")
    may_reuse = args.port is None and not args.desktop_icon
    named = args.runbook or args.set
    if may_reuse and not (named or given or args.resource):
        link = icon.running(browsers, _PANEL_PORT)
        if link:
            out.line(f"The panel is already running, at {link}")
            out.line("Keep that address to yourself: it can start and approve runs. "
                     "`astromech ui --stop` closes the panel.")
            if not args.no_browser:
                webbrowser.open(link)
            return _Result(0, {"command": "ui", "outcome": "already-running"})
    svc = services()
    crews = Path(os.path.abspath(args.sqlite_path)).parent / "droid-crews.json"
    # Where the droids are reached. The panel's own checks and the runs it starts read it too.
    os.environ[connections.FILE_ENV] = str(crews.with_name("droid-connections.json"))
    if args.runbook:
        only = Book("", args.runbook, args.resource or "", given, {}, args.log_folder, {})
        board = Board(_open_book(args, svc, only, run_id=args.run_id), crews=crews)
    else:
        folder = args.sets or (args.set.absolute().parent if args.set else Path("sets"))
        if not args.set and not folder.is_dir():
            raise UsageError("say which runbook (--runbook package.module:name) or which "
                             f"runbook set (--set FILE): there is no folder {folder} to "
                             "pick a set from")
        board = Board(folder=folder.absolute(), open_book=lambda book: _open_book(
            args, svc, book, in_set=True),
            groups=groups_path(args.groups_file, "sqlite", args.sqlite_path), crews=crews,
            jobs=crews.with_name("panel-jobs.json"))
        if args.set:
            try:
                board.load(args.set, given, args.resource)
            except Refused as exc:
                raise UsageError(str(exc)) from exc
        elif given or args.resource:
            raise UsageError("--parameter and --resource need --runbook or --set")
    if args.desktop_icon:  # now that all it would open is known to load
        return _desktop_icon(args, out)
    if may_reuse and named and icon.running(browsers, _PANEL_PORT):
        raise UsageError(
            "the panel is already running, and may have something else open. Open it with "
            "`astromech ui`, close it with `astromech ui --stop`, or add --port 0 to start "
            "another one beside it")
    try:
        serve(board, _PANEL_PORT if args.port is None else args.port,
              not args.no_browser, out.line, args.port is None, browsers, _PANEL_PORT)
    except (OSError, OverflowError) as exc:  # the port is taken
        raise UsageError(f"the panel could not start: {exc}") from exc
    return _Result(0, {"command": "ui", "outcome": "closed"})


def _panel_without_terminal(
    args: argparse.Namespace, browsers: Browsers, out: Output,
) -> _Result:
    from .panel import icon

    if args.stop:
        try:
            stopped = icon.stop(browsers, _PANEL_PORT if args.port is None else args.port)
        except icon.IconError as exc:
            raise UsageError(f"the panel could not be closed: {exc}") from exc
        out.line("The panel is closed. A run that is going carries on" if stopped
                 else "The panel isn't running")
        return _Result(0, {"command": "ui", "outcome": "closed" if stopped else "not-running"})
    words = [word for word in args.words if word != "--from-icon"]
    log = Path(os.path.abspath(args.sqlite_path)).with_name(icon.LOG_NAME)
    try:
        icon.open_panel(browsers, _PANEL_PORT,
                        lambda: icon.start_hidden(words, _PANEL_PORT, log),
                        icon.installed_app(_PANEL_PORT))
    except (icon.IconError, OSError) as exc:
        icon.show_error(str(exc))
        raise UsageError(str(exc)) from exc
    return _Result(0, {"command": "ui", "outcome": "opened"})


def _desktop_icon(args: argparse.Namespace, out: Output) -> _Result:
    from .panel import icon

    if sys.platform != "win32":
        raise UsageError("--desktop-icon only works on Windows for now")
    if args.port is not None:
        raise UsageError("the icon always uses the panel's usual port: leave --port off")
    # argparse takes a shortened option too.
    words = [word for word in args.words
             if len(word) < 3 or not "--desktop-icon".startswith(word)]
    # The icon won't have this terminal's environment variables, so say what they said.
    words += ["--store=sqlite", f"--sqlite-path={os.path.abspath(args.sqlite_path)}"]
    for option, value in (("--sets", args.sets), ("--resource", args.resource),
                          ("--groups-file", args.groups_file)):
        if value:
            words.append(f"{option}={value}")
    try:
        icon.make_icon([*words, "--from-icon"])
    except (icon.IconError, OSError) as exc:
        raise UsageError(f"the icon could not be made: {exc}") from exc
    out.line("Astromech is on your desktop. Its icon starts the panel with no terminal, and "
             "opens it. `astromech ui --stop` closes the panel")
    return _Result(0, {"command": "ui", "outcome": "icon-made"})


def _open_book(
    args: argparse.Namespace, svc: Services, book: Book, *,
    run_id: str | None = None, in_set: bool = False,
) -> Driver:
    """Get one runbook ready for the panel."""
    from .panel import Driver, Field, SetError
    from .panel.driver import Commands

    try:
        runbook = load_runbook(book.runbook)
    except UsageError as exc:
        if not in_set:
            raise
        raise SetError(f"{book.name} didn't load: {exc}") from exc
    if runbook.declares_parameters:
        if problem := unknown_parameters(book, [d.name for d in runbook.parameters]):
            raise SetError(f"{book.name}: {problem}") if in_set else UsageError(problem)
        fields = [Field(d.name, d.description, bool(d.required), d.default,
                        book.parameters.get(d.name, d.default or ""), d.choices,
                        remember=bool(d.choices) and d.name not in book.parameters)
                  for d in runbook.parameters]
    else:
        fields = [Field(name, value=book.parameters.get(name, ""))
                  for name in {**book.parameters, **book.browse}]
    if run_id:
        _require_run(svc, runbook, run_id)
    log_folder = book.log_folder or args.log_folder
    if in_set and log_folder is not None and not log_folder.is_dir():
        raise SetError(f"{book.name}: there is no folder {log_folder} for its logs.")

    def read_status(run_id: str) -> dict[str, Any] | None:
        if svc.runs.get(runbook.runbook_id, run_id) is None:
            return None
        asked = argparse.Namespace(**{**vars(args), "run_id": run_id})
        quiet = Output(io.StringIO(), azure_devops=False, quiet=True)
        return cmd_status(asked, runbook, lambda: svc, quiet).payload

    # The same settings this command was given, so a run the panel starts and
    # one started by hand use the same store.
    database = os.path.abspath(args.sqlite_path)
    settings = {
        "--runbook": book.runbook, "--store": "sqlite", "--sqlite-path": database,
        "--table-name": args.table_name, "--approvals-table": args.approvals_table,
        "--audit-store": args.audit_store, "--audit-table": args.audit_table,
        "--audit-file": args.audit_file, "--lease-ttl": str(args.lease_ttl),
    }
    if args.workload_identity:
        settings["--workload-identity"] = args.workload_identity
    environ = dict(os.environ)
    environ.setdefault("PYTHONIOENCODING", "utf-8")
    environ.pop("ASTROMECH_RESULT_FILE", None)  # that is for this command, not its runs

    def shown(command: str, run_id: str, *extra: str) -> str:
        usual = vars(build_parser({}).parse_args(["status"]))
        parts = [f"{flag}={value}" for flag, value in settings.items()
                 if value != str(usual[flag[2:].replace("-", "_")])]
        if command in ("repin", "reopen"):
            extra = (*extra, "--by=<your name>", "--reason=<why>")
        line = ["astromech", command, f"--run-id={run_id}", *parts, *extra]
        return _to_type(line)

    return Driver(
        runbook_id=runbook.runbook_id, version=runbook.version.fingerprint,
        stages=_stage_rows(runbook, None, None), fields=fields,
        lists_parameters=runbook.declares_parameters, resource=book.resource,
        user=getpass.getuser(), folder=Path(database).parent / "panel",
        commands=Commands(
            program=[sys.executable, "-m", "astromech"],
            flags=[*(f"{flag}={value}" for flag, value in settings.items()),
                   "--log-format=plain"],
            environ=environ, shown=shown),
        read_status=read_status, run_id=run_id, log_folder=log_folder,
        read_trail=lambda run_id: (
            svc.audit_reader.read_run(runbook.runbook_id, run_id) if svc.audit_reader else []),
        recent_runs=lambda most: svc.recent_runs(runbook.runbook_id, most),
    )


_COMMANDS = {
    "plan": cmd_plan,
    "run": cmd_run,
    "status": cmd_status,
    "pause": cmd_pause,
    "approve": cmd_approve,
    "reopen": cmd_reopen,
    "repin": cmd_repin,
    "audit": cmd_audit,
}


# --------------------------------------------------------------------------- #
# The same commands, on a runbook set (--set)
# --------------------------------------------------------------------------- #

# The settings a command we tell someone to type needs, to find the same runs.
_STORE_FLAGS = (
    "--store", "--sqlite-path", "--table-endpoint", "--table-name", "--approvals-table",
    "--credential", "--client-id", "--audit-store", "--audit-table", "--audit-file",
    "--audit-container", "--blob-endpoint",
)


def _command_line(
    args: argparse.Namespace, environ: Mapping[str, str], command: str, name: str | None,
    *extra: str,
) -> str:
    """What a person would type to act on this trip's run of `name`, or on the
    run of the one --runbook if there is no set."""
    usual = vars(build_parser(environ).parse_args(["status"]))
    which = ([f"--set={args.set}", f"--name={name}"] if args.set
             else [f"--runbook={args.runbook}"] if args.runbook != usual["runbook"] else [])
    parts = ["astromech", command, *which, f"--run-id={args.run_id}"]
    for flag in _STORE_FLAGS:
        key = flag[2:].replace("-", "_")
        value = getattr(args, key)
        if key == "audit_store" and args.store == "sqlite" and value == "table":
            continue
        if value and str(value) != str(usual[key]):
            parts.append(f"{flag}={value}")
    if args.audit_allow_mutable and not usual["audit_allow_mutable"]:
        parts.append("--audit-allow-mutable")
    if args.table_connection_string != usual["table_connection_string"]:
        # It holds a key, so it isn't printed.
        parts.append("--table-connection-string=<the same as before>")
    parts += extra
    return _to_type(parts)


def _to_type(words: Sequence[str]) -> str:
    """The command, quoted so that a person can paste it: for PowerShell on Windows,
    and for bash elsewhere."""
    return " ".join(map(_for_powershell, words)) if os.name == "nt" else shlex.join(words)


def _for_powershell(word: str) -> str:
    if re.fullmatch(r"[\w./:\\=+~-]+", word):
        return word
    if not re.search(r'["$`]', word):
        return f'"{word}"'  # cmd reads this the same way
    return "'" + word.replace("'", "''") + "'"


def _rewrite_hints(
    args: argparse.Namespace, environ: Mapping[str, str], out: Output, name: str,
    run_id: str,
) -> None:
    # With the " --by " after it, so 42-Apply can't match inside 42-Apply-2.
    out.rewrites[f"astromech repin --run-id {run_id} --by "] = (
        _command_line(args, environ, "repin", name) + " --by ")
    out.rewrites[_reopen_hint(run_id)] = (
        _command_line(args, environ, "reopen", name) + " --stage ")


def _where(trip: trips.Trip, step: trips.Step) -> dict[str, str]:
    return {"run_id": trip.id, "runbook": step.book.name,
            "runbook_run_id": trip.run_id(step) if trip.id else ""}


def _trip_at(
    steps: Sequence[trips.Step], records: Mapping[str, RunRecord]
) -> trips.Step:
    """The first runbook that hasn't finished, or else the last."""
    for step in steps:
        record = records.get(step.book.name)
        if record is None or record.state is not RunState.SUCCEEDED:
            return step
    return steps[-1]


def _records_at(
    args: argparse.Namespace, trip: trips.Trip, chosen: Sequence[trips.Step], runs: RunLog,
) -> dict[str, RunRecord]:
    """The trip's runs, by runbook name. It notes which of `chosen` the trip is
    at, so a refusal from here on can say so."""
    records = {}
    for step in trip.steps:
        args.at = step.book.name  # the one to name if its run is refused
        record = trip.find(runs, step)
        if record is not None:
            records[step.book.name] = record
    args.at = _trip_at(chosen, records).book.name
    return records


def _trip_groups(
    args: argparse.Namespace, trip: trips.Trip, starting: bool
) -> list[Any]:
    """Only read if some runbook has to be filled in, or --group needs checking."""
    if not starting and not args.group:
        return []
    path = groups_path(args.groups_file, args.store, args.sqlite_path)
    return trips.groups_for(trip.set, path, args.group)


def _trip_run(
    args: argparse.Namespace, trip: trips.Trip, services: Callable[[], Services],
    out: Output, environ: Mapping[str, str],
) -> _Result:
    whole = not args.name
    chosen = list(trip.steps) if whole else [trip.step(args.name)]
    svc = services()
    records = _records_at(args, trip, chosen, svc.runs)
    typed = _parse_parameters(args, strict=True)
    trips.check_typed(trip, chosen, records, typed, args.resource)
    starting = any(step.book.name not in records for step in chosen)
    environment = trips.pick_environment(trip, records, args.environment, starting=starting)
    groups = _trip_groups(args, trip, starting)

    runner: Runner | None = None
    stopped: str | None = None  # why it stops although the runbook finished
    for step in chosen:
        book, runbook, run_id = step.book, step.runbook, trip.run_id(step)
        args.at = book.name
        record = trip.find(svc.runs, step)
        if record is not None and record.state is RunState.SUCCEEDED:
            out.line(f"{book.name}: run {run_id} is done.")
            result = RunResult(RunOutcome.SUCCEEDED, record)
            continue
        if record is None:
            parameters, resource = trips.start_values(
                step, typed, args.resource,
                trips.filler(trip, step, environment, groups, svc.runs, svc.audit_reader),
                whole=whole)
        else:  # it keeps what it began with
            parameters, resource = dict(record.parameters), record.resource_id
        try:  # before anything is created or written
            check_parameters(runbook, run_id, parameters,
                             runs=svc.runs, approvals=svc.approvals)
        except ParameterError as exc:
            hint = ""
            if record is None:
                hint = (" Give it with --parameter NAME=value."
                        + (trips.only_this(step) if whole else ""))
            raise UsageError(f"{book.name}: {exc}.{hint}") from exc
        if runner is None:
            svc.ensure_storage()
            _check_runner_cannot_approve(args, svc, out)
            _warn_if_audit_editable(args, out)
            runner = Runner(
                lock=svc.lock, ledger=svc.ledger, runs=svc.runs, approvals=svc.approvals,
                audit=svc.audit, audit_reader=svc.audit_reader,
                clock=svc.clock, workload_identity=svc.workload_identity,
                lease_ttl=timedelta(seconds=args.lease_ttl),
                progress=out.stage_event,
            )
        _rewrite_hints(args, environ, out, book.name, run_id)
        out.line(f"{book.name}: run {run_id}")
        try:
            result = runner.run(
                runbook, run_id=run_id, resource_id=resource, started_by=args.started_by,
                parameters=parameters, trip=trip.id, environment=environment,
            )
        except (ParameterError, RunMismatchError) as exc:
            raise UsageError(str(exc)) from exc
        out.group(f"Run {run_id} of {runbook.runbook_id}: {result.outcome.value}")
        _print_stages(out, _stage_rows(runbook, result.run, svc))
        out.end_group()
        _report_outcome(
            out, result.outcome, result.stage, result.message, run_id,
            approve=_command_line(args, environ, "approve", book.name,
                                  f"--stage={result.stage}"))
        if result.outcome is RunOutcome.FAILED:
            _say_what_next(out, _stage_rows(runbook, result.run, svc), result.stage, run_id)
        if result.outcome is not RunOutcome.SUCCEEDED:
            break
        # It finished just now: an address its last stage left is for a person.
        if whole and book.link and step is not trip.steps[-1] and svc.audit_reader:
            address, for_a_person = web_address(
                svc.audit_reader.read_run(runbook.runbook_id, run_id),
                list(runbook.definition)[-1].value)
            if for_a_person:
                stopped = (f"{book.name} left {book.link}: {address}. Once you have dealt "
                           "with it, give the same command again to carry on.")
                out.issue("warning", stopped)
                break

    outcome = RunOutcome.PAUSED if stopped else result.outcome
    code = outcome.exit_code
    if outcome is RunOutcome.WAITING_FOR_APPROVAL and args.wait_ok:
        code = 0
    payload: dict[str, Any] = {
        "command": "run",
        "runbook_id": runbook.runbook_id,
        **_where(trip, step),
        "environment": environment,
        "resource_id": result.run.resource_id if result.run else None,
        "outcome": outcome.value,
        "stage": result.stage,
        "message": stopped or result.message,
        "run": _run_row(result.run, svc) if result.run else None,
        "stages": _stage_rows(runbook, result.run, svc),
    }
    if result.run is not None:
        payload["runbook_version"] = _pin(svc, result.run, runbook).payload
    return _Result(code, payload)


def _trip_plan(
    args: argparse.Namespace, trip: trips.Trip, services: Callable[[], Services],
    out: Output,
) -> _Result:
    """List what a run of the set would use. Starts and writes nothing."""
    chosen = [trip.step(args.name)] if args.name else list(trip.steps)
    svc: Services | None = None
    records: dict[str, RunRecord] = {}
    if trip.id:
        try:
            svc = services()
        except UsageError:  # no store named, so there is no trip to look at
            pass
        else:
            records = _records_at(args, trip, chosen, svc.runs)
    args.at = _trip_at(chosen, records).book.name
    starting = any(step.book.name not in records for step in chosen)
    environment = trips.pick_environment(trip, records, args.environment, starting=starting)
    groups = _trip_groups(args, trip, starting)
    listed = []
    for step in chosen:
        name, runbook = step.book.name, step.runbook
        stages = _stage_rows(runbook, None, None)
        values = trips.plan_values(
            trip, step, records.get(name),
            trips.filler(trip, step, environment, groups,
                         svc.runs if svc else None, svc.audit_reader if svc else None))
        out.line(f"{name} (runbook {runbook.runbook_id}):")
        _print_stages(out, stages)
        out.line("  Values:")
        for one in values:
            if one["missing"]:
                out.line(f"    {one['name']}: missing. {one['missing']}")
            else:
                out.line(f"    {one['name']} = \"{one['value']}\" ({', '.join(one['from'])})")
        listed.append({"runbook": name, "runbook_id": runbook.runbook_id,
                       "stages": stages, "values": values})
    at = _trip_at(chosen, records)
    return _Result(0, {
        "command": "plan", "outcome": "plan", "runbook_id": at.runbook.runbook_id,
        **_where(trip, at), "environment": environment, "runbooks": listed,
    })


def _trip_status(
    args: argparse.Namespace, trip: trips.Trip, services: Callable[[], Services],
    out: Output, environ: Mapping[str, str],
) -> _Result:
    """Every runbook of the trip. The exit code is that of the one it is at."""
    svc = services()
    records = _records_at(args, trip, trip.steps, svc.runs)
    if not records:
        raise UsageError(f"trip {trip.id} has no runs")
    at = _trip_at(trip.steps, records)
    found: _Result | None = None
    rows = []
    for step in trip.steps:
        name, run_id = step.book.name, trip.run_id(step)
        outcome = "not-started"
        if name in records:
            _rewrite_hints(args, environ, out, name, run_id)
            asked = argparse.Namespace(**{**vars(args), "run_id": run_id})
            out.line(f"{name}:")
            one = cmd_status(asked, step.runbook, services, out)
            outcome = one.payload["outcome"]
            if step is at:
                found = one
        else:
            out.line(f"{name}: run {run_id} not started")
        rows.append({"runbook": name, "runbook_run_id": run_id, "outcome": outcome})
    if found is None:
        found = _Result(RunOutcome.PAUSED.exit_code, {
            "command": "status", "runbook_id": at.runbook.runbook_id,
            "outcome": RunOutcome.PAUSED.value, "stage": None,
            "message": f"{at.book.name} hasn't started; give the run command again to "
                       "carry on",
        })
    found.payload.update(_where(trip, at), runbooks=rows)
    return found


def _load_in_set(book: Any) -> Runbook:
    try:
        return load_runbook(book.runbook)
    except UsageError as exc:
        raise UsageError(f"{book.name} didn't load: {exc}") from exc


def _set_command(
    args: argparse.Namespace, services: Callable[[], Services], out: Output,
    environ: Mapping[str, str],
) -> _Result:
    if args.runbook:
        raise UsageError("give --runbook or --set, not both")
    if args.command != "plan" and not args.run_id:
        raise UsageError("say which run: --run-id (defaults to BUILD_BUILDID in a pipeline)")
    trip = trips.open_trip(args.set, args.run_id or "", _load_in_set)
    if args.command == "plan":
        return _trip_plan(args, trip, services, out)
    if args.command == "run":
        return _trip_run(args, trip, services, out, environ)
    if not args.name:
        if args.command == "status":
            return _trip_status(args, trip, services, out, environ)
        names = ", ".join(step.book.name for step in trip.steps)
        raise UsageError(f"say which runbook of the set: --name, one of {names}")
    step = trip.step(args.name)
    args.at = step.book.name
    trip.find(services().runs, step)  # refuses another trip's run
    run_id = trip.run_id(step)
    _rewrite_hints(args, environ, out, step.book.name, run_id)
    asked = argparse.Namespace(**{**vars(args), "run_id": run_id})
    result = _COMMANDS[args.command](asked, step.runbook, services, out)
    result.payload.update(_where(trip, step))
    return result


def _set_fields(args: argparse.Namespace) -> dict[str, str]:
    """Which runbook of the set a command that failed was at."""
    if args.command not in _COMMANDS or not args.set:
        return {}
    name = getattr(args, "at", None) or args.name or ""
    return {"runbook": name,
            "runbook_run_id": f"{args.run_id}-{name}" if name and args.run_id else ""}


# --------------------------------------------------------------------------- #
# Argument parsing
# --------------------------------------------------------------------------- #


class _DefaultValue(str):
    """A default that can be told apart from the same value given by hand."""


# What --audit-store is when nobody says: `main` turns it into `table` for
# --store sqlite, which has no blobs.
_AUDIT_STORE_DEFAULT = _DefaultValue("blob")
# What --store is when nobody says: `main` turns it into `sqlite` for `ui`.
_STORE_DEFAULT = _DefaultValue("azure")

_STORES = ("azure", "sqlite")
_AUDIT_STORES = ("table", "blob", "file")


def build_parser(environ: Mapping[str, str]) -> argparse.ArgumentParser:
    env = environ.get
    # What every command that keeps or reads something takes, `groups` included.
    basic = argparse.ArgumentParser(add_help=False)
    basic.add_argument("--store", choices=_STORES,
                       default=env("ASTROMECH_STORE", _STORE_DEFAULT),
                       help="keep state in Azure Tables (default) or in a local "
                            "SQLite file [ASTROMECH_STORE]")
    basic.add_argument("--sqlite-path",
                       default=env("ASTROMECH_SQLITE_PATH", ".astromech/state.db"),
                       help="the SQLite file, with --store sqlite "
                            "[ASTROMECH_SQLITE_PATH]")
    basic.add_argument("--result-file", default=env("ASTROMECH_RESULT_FILE"),
                       help="write the result as JSON here [ASTROMECH_RESULT_FILE]")
    basic.add_argument("--json", action="store_true",
                       help="print only the JSON result")
    basic.add_argument("--log-format", choices=("auto", "plain", "azure-devops"),
                       default=env("ASTROMECH_LOG_FORMAT", "auto"),
                       help="azure-devops adds logging commands; auto turns them on "
                            "when TF_BUILD=True")
    basic.add_argument("-v", "--verbose", action="store_true")

    groups_file = argparse.ArgumentParser(add_help=False)
    groups_file.add_argument(
        "--groups-file", default=env("ASTROMECH_GROUPS_FILE"),
        help="the variable groups' file (default: variable-groups.json beside the "
             "SQLite file) [ASTROMECH_GROUPS_FILE]")

    of_set = argparse.ArgumentParser(add_help=False)
    of_set.add_argument("--set", type=Path, metavar="FILE",
                        help="act on a runbook set (JSON) instead of one --runbook")
    of_set.add_argument("--name", metavar="RUNBOOK",
                        help="one runbook of the --set, by its name there")

    filling = argparse.ArgumentParser(add_help=False, parents=[groups_file])
    filling.add_argument("--environment", metavar="NAME", help="the --set's environment")
    filling.add_argument("--group", action="append", metavar="NAME[=RUNBOOK]",
                         help="use this variable group for the whole --set, or for one "
                              "runbook, instead of the set's own groups; repeat for more")

    common = argparse.ArgumentParser(add_help=False, parents=[basic])
    common.add_argument("--runbook",default=env("ASTROMECH_RUNBOOK", ""),
                        help="package.module:name of the Runbook [ASTROMECH_RUNBOOK]")
    common.add_argument("--run-id", default=env("ASTROMECH_RUN_ID") or env("BUILD_BUILDID"),
                        help="the run to act on [ASTROMECH_RUN_ID, then BUILD_BUILDID]")
    common.add_argument("--table-endpoint", default=env("ASTROMECH_TABLE_ENDPOINT"),
                        help="https://<account>.table.core.windows.net [ASTROMECH_TABLE_ENDPOINT]")
    common.add_argument("--table-name", default=env("ASTROMECH_TABLE_NAME", "astromech"),
                        help="table holding locks, ledger and runs [ASTROMECH_TABLE_NAME]")
    common.add_argument("--table-connection-string",
                        default=env("ASTROMECH_TABLE_CONNECTION_STRING"),
                        help="for a local emulator such as Azurite only; refused "
                             "for any other host [ASTROMECH_TABLE_CONNECTION_STRING]")
    common.add_argument("--credential", choices=("managed-identity", "azure-pipelines",
                                                       "github-actions"),
                        default=env("ASTROMECH_CREDENTIAL", "managed-identity"),
                        help="how to sign in to the table [ASTROMECH_CREDENTIAL]")
    common.add_argument("--client-id", default=env("ASTROMECH_CLIENT_ID"),
                        help="user-assigned managed identity client id [ASTROMECH_CLIENT_ID]")
    common.add_argument("--workload-identity", default=env("ASTROMECH_WORKLOAD_IDENTITY"),
                        help="a label for this identity in the audit trail; the "
                             "identity itself is read from the sign-in token "
                             "[ASTROMECH_WORKLOAD_IDENTITY]")
    common.add_argument("--approvals-table",
                        default=env("ASTROMECH_APPROVALS_TABLE", "astromechapprovals"),
                        help="table holding approvals, kept apart so the runner's "
                             "identity can be read-only on it "
                             "[ASTROMECH_APPROVALS_TABLE]")
    common.add_argument("--audit-store", choices=_AUDIT_STORES,
                        default=env("ASTROMECH_AUDIT_STORE", _AUDIT_STORE_DEFAULT),
                        help="where the audit trail goes: write-once append "
                             "blobs (default), its own table (default with "
                             "--store sqlite), or a local file; table and file "
                             "can be edited [ASTROMECH_AUDIT_STORE]")
    common.add_argument("--blob-endpoint", default=env("ASTROMECH_BLOB_ENDPOINT"),
                        help="https://<account>.blob.core.windows.net, with "
                             "--audit-store blob; defaults to the table endpoint's "
                             "account [ASTROMECH_BLOB_ENDPOINT]")
    common.add_argument("--audit-container",
                        default=env("ASTROMECH_AUDIT_CONTAINER", "astromech-audit"),
                        help="container under an immutability policy, with "
                             "--audit-store blob [ASTROMECH_AUDIT_CONTAINER]")
    common.add_argument("--audit-allow-mutable", action="store_true",
                        default=env("ASTROMECH_AUDIT_ALLOW_MUTABLE", "").lower() == "true",
                        help="write to a container with no immutability policy "
                             "(emulators and trials only) [ASTROMECH_AUDIT_ALLOW_MUTABLE]")
    common.add_argument("--audit-table",
                        default=env("ASTROMECH_AUDIT_TABLE", "astromechaudit"),
                        help="table for the audit trail, separate from --table-name "
                             "[ASTROMECH_AUDIT_TABLE]")
    common.add_argument("--audit-file",
                        default=env("ASTROMECH_AUDIT_FILE", "astromech-audit.jsonl"),
                        help="JSON-lines file, with --audit-store file "
                             "[ASTROMECH_AUDIT_FILE]")
    common.add_argument("--lease-ttl", type=int,
                        default=int(env("ASTROMECH_LEASE_TTL", "300")),
                        help="lease length in seconds [ASTROMECH_LEASE_TTL]")

    parser = argparse.ArgumentParser(
        prog="astromech",
        description="Run Astromech runbooks. Exit codes: 0 done, 1 failed, "
                    "2 waiting for approval, 3 needs a look, 4 busy, "
                    "5 runbook changed since the run began, 6 paused (run the "
                    "same run id again to keep waiting), 64 bad request.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    models = ("which AI does the work, such as ClaudeCode, Codex, Grok or Gemini, for a "
              "runbook with a parameter called models; the same as --parameter models=NAME")
    sub.add_parser("plan", parents=[common, of_set, filling],
                   help="list the stages; with --run-id, where that run is")

    run = sub.add_parser("run", parents=[common, of_set, filling],
                         help="run or resume a run")
    run.add_argument("--trip", metavar="ID",
                     help="with --runbook: record a new run as part of this trip through "
                          "a set, so that --set commands find it under ID-NAME")
    run.add_argument("--resource", default=env("ASTROMECH_RESOURCE"),
                     help="what the run acts on (one lease per resource) "
                          "[ASTROMECH_RESOURCE]")
    run.add_argument("--parameter", action="append", metavar="KEY=VALUE",
                     help="a run parameter; repeat for more")
    run.add_argument("--models", metavar="NAME", help=models)
    run.add_argument("--parameters-file", help="JSON object of string parameters")
    run.add_argument("--started-by",
                     default=env("BUILD_REQUESTEDFOR") or env("USERNAME")
                     or env("USER") or "astromech-cli",
                     help="who asked for the run [BUILD_REQUESTEDFOR]")
    run.add_argument("--allow-self-approval", action="store_true",
                     default=env("ASTROMECH_ALLOW_SELF_APPROVAL", "").lower() == "true",
                     help="run even if this identity can write approvals (trials "
                          "only: a run could then approve its own gates) "
                          "[ASTROMECH_ALLOW_SELF_APPROVAL]")
    run.add_argument("--wait-ok", action="store_true",
                     help="exit 0 (not 2) when the run stops at a gate; the "
                          "'outcome' output still says waiting-for-approval")

    sub.add_parser("status", parents=[common, of_set], help="report a run's state")

    pause = sub.add_parser("pause", parents=[common, of_set],
                           help="ask a run that is going to stop before its next stage")
    pause.add_argument("--by", default=env("BUILD_REQUESTEDFOR") or env("USERNAME")
                       or env("USER"), help="who is asking [BUILD_REQUESTEDFOR]")
    pause.add_argument("--cancel", action="store_true",
                       help="take it back, if the run hasn't paused yet")

    approve = sub.add_parser("approve", parents=[common, of_set],
                             help="record who approved a gated stage of a run")
    approve.add_argument("--stage", required=True)
    approve.add_argument("--by", dest="approved_by",
                         help="who approved (required; the caller looks this up, "
                              "for example from the pipeline's approval record)")
    approve.add_argument("--evidence", "--reference", dest="evidence", default="",
                         help="where the approval is recorded (a URL or ticket id)")
    approve.add_argument("--require-distinct-approver", action="store_true",
                         default=env("ASTROMECH_REQUIRE_DISTINCT_APPROVER", "").lower()
                         == "true",
                         help="refuse if the only approver is who started the run "
                              "(four eyes) [ASTROMECH_REQUIRE_DISTINCT_APPROVER]")

    repin =sub.add_parser("repin", parents=[common, of_set],
                           help="accept that the runbook changed since a run began")
    repin.add_argument("--by", dest="approved_by",
                       help="who accepts the change (required)")
    repin.add_argument("--reason", help="why (required; it goes in the audit trail)")

    sub.add_parser("audit", parents=[common, of_set],
                   help="print a run's audit trail and check its hash chain")

    reopen = sub.add_parser("reopen", parents=[common, of_set],
                            help="put a stuck or failed stage back to not started")
    reopen.add_argument("--stage", required=True)
    reopen.add_argument("--reason", required=True)
    reopen.add_argument("--by", default=env("BUILD_REQUESTEDFOR") or env("USERNAME")
                        or env("USER"))
    reopen.add_argument("--confirm-irreversible", action="store_true",
                        help="required to reopen an irreversible stage")

    groupcommands.add_parser(sub, argparse.ArgumentParser(
        add_help=False, parents=[basic, groups_file]))

    ui = sub.add_parser("ui", parents=[common, groups_file],
                        help="run a runbook, or a set of them, from a page in the "
                             "browser (this computer only, --store sqlite)")
    ui.add_argument("--set", type=Path, metavar="FILE",
                    help="open a runbook set (JSON) instead of one --runbook")
    ui.add_argument("--sets", type=Path, metavar="FOLDER",
                    default=Path(env("ASTROMECH_SETS", "")) if env("ASTROMECH_SETS") else None,
                    help="where the page looks for sets to pick from (default: the "
                         "folder --set is in, or \"sets\") [ASTROMECH_SETS]")
    ui.add_argument("--resource", default=env("ASTROMECH_RESOURCE"),
                    help="what the run acts on; you can change it on the page "
                         "[ASTROMECH_RESOURCE]")
    ui.add_argument("--parameter", action="append", metavar="KEY=VALUE",
                    help="fill in a box; repeat for more. Nothing starts by itself")
    ui.add_argument("--models", metavar="NAME", help=models)
    ui.add_argument("--parameters-file", help="JSON object of string parameters to fill in")
    ui.add_argument("--log-folder", type=Path, metavar="FOLDER",
                    help="where the runbook writes a log of its own, named "
                         "<run id>.log, to show who said what")
    ui.add_argument("--port", type=int,
                    help=f"the port to use (default: {_PANEL_PORT}, or any free one if "
                         "another program has that; 0 means any free one, for a second "
                         "panel)")
    ui.add_argument("--no-browser", action="store_true",
                    help="print the address but don't open it")
    ui.add_argument("--forget-browsers", action="store_true",
                    help="forget every browser the panel remembers, and stop without "
                         "opening it")
    ui.add_argument("--desktop-icon", action="store_true",
                    help="put an icon on the desktop that opens this with no terminal, and "
                         "stop without opening it (Windows only)")
    ui.add_argument("--stop", action="store_true",
                    help="close the panel that is running. A run that is going carries on")
    ui.add_argument("--from-icon", action="store_true", help=argparse.SUPPRESS)

    # No `common` options: it only reads a log, so it needs no runbook or store.
    scomp = sub.add_parser("scomp", help="Scomp Trace: watch a live log in the "
                                         "browser (read only, this computer only)")
    scomp.add_argument("log", type=Path,
                       help="the log file, or a folder to watch the newest .log in it")
    scomp.add_argument("--port", type=int, default=0,
                       help="the port to use (default: any free one)")
    scomp.add_argument("--no-browser", action="store_true",
                       help="print the address but don't open it")
    return parser


def cmd_scomp(args: argparse.Namespace, stream: IO[str]) -> int:
    from .scomp import find_log, watch  # only this command needs a web server

    try:
        log = find_log(args.log)
        if not log.parent.is_dir():
            raise FileNotFoundError(f"there is no folder {log.parent}")
        watch(log.resolve(), args.port, not args.no_browser,
              lambda text: print(text, file=stream, flush=True))
    except (OSError, OverflowError) as exc:  # no such log, or the port is taken
        print(f"error: {exc}", file=stream)
        return EXIT_USAGE
    return 0


# Options that have a new name. The old one is refused, saying what to use.
_RENAMED = {"--input": "--parameter", "--inputs-file": "--parameters-file"}


def main(
    argv: Sequence[str] | None = None,
    *,
    services_factory: ServicesFactory | None = None,
    environ: Mapping[str, str] | None = None,
    stdout: IO[str] | None = None,
) -> int:
    """Entry point. Returns the exit code (see the module docstring)."""
    environ = os.environ if environ is None else environ
    stream = sys.stdout if stdout is None else stdout
    parser = build_parser(environ)
    try:
        for word in sys.argv[1:] if argv is None else argv:
            if new := _RENAMED.get(word.partition("=")[0]):
                parser.error(f"{word.partition('=')[0]} is now {new}")
        args = parser.parse_args(argv)
        args.words = list(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:  # argparse already printed why
        return 0 if exc.code == 0 else EXIT_USAGE
    if args.command == "scomp":
        return cmd_scomp(args, stream)
    if args.command in ("ui", "groups") and args.store is _STORE_DEFAULT:
        args.store = "sqlite"
    if args.store == "sqlite" and getattr(args, "audit_store", None) is _AUDIT_STORE_DEFAULT:
        args.audit_store = "table"

    if args.log_format == "auto":
        ado = environ.get("TF_BUILD", "").lower() == "true"
    else:
        ado = args.log_format == "azure-devops"
    out = Output(stream, azure_devops=ado, quiet=args.json)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr,
    )
    factory = services_factory or (
        sqlite_services if args.store == "sqlite" else table_services)
    cache: list[Services] = []

    def services() -> Services:
        if not cache:
            # argparse checks `choices` for the flag, not for the environment.
            if services_factory is None and args.store not in _STORES:
                raise UsageError(f"ASTROMECH_STORE must be azure or sqlite, "
                                 f"not {args.store!r}")
            cache.append(factory(args, environ))
        return cache[0]

    try:
        if args.command == "ui":  # it can open without a runbook
            result = cmd_ui(args, services, out)
        elif args.command == "groups":
            path = groups_path(args.groups_file, args.store, args.sqlite_path)
            result = _Result(0, groupcommands.run(args, path, out.line))
        elif args.set:
            result = _set_command(args, services, out, environ)
        else:
            for option in ("name", "environment", "group"):
                if getattr(args, option, None):
                    raise UsageError(f"--{option} needs --set")
            runbook = load_runbook(args.runbook)
            if args.run_id:
                out.rewrites[_reopen_hint(args.run_id)] = (
                    _command_line(args, environ, "reopen", None) + " --stage ")
            result = _COMMANDS[args.command](args, runbook, services, out)
    except (UsageError, SetError, GroupError) as exc:
        out.issue("error", str(exc))
        return _finish(out, args, _Result(EXIT_USAGE, {
            "command": args.command, "outcome": "bad-request", "message": str(exc),
            "run_id": getattr(args, "run_id", None), **_set_fields(args),
        }))
    except Exception as exc:  # anything unexpected (sign-in, network, a bug)
        # Never a bare traceback with exit 1, which a pipeline would read as
        # "the runbook failed": say what went wrong and that it needs a look.
        _log.debug("command %s failed", args.command, exc_info=exc)
        kind = "store error" if isinstance(exc, (RunError, LedgerError)) else "error"
        message = f"{kind}, nothing more was done: {type(exc).__name__}: {exc}"
        out.issue("error", message)
        return _finish(out, args, _Result(3, {
            "command": args.command, "outcome": RunOutcome.INDETERMINATE.value,
            "message": message, "run_id": getattr(args, "run_id", None), **_set_fields(args),
        }))
    return _finish(out, args, result)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
