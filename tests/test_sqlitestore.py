"""The SQLite table back end, and the command line running on it."""

from __future__ import annotations

import argparse
import io
import json
import multiprocessing
import sqlite3
import sys
import threading
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any

import pytest
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)

from astromech.cli import (
    EXIT_USAGE,
    Services,
    build_parser,
    main,
    sqlite_services,
)
from astromech.models import Reversibility, Stage
from astromech.operations import LongRunningOperation
from astromech.runner import Runbook, StageContext
from astromech.sqlitestore import SqliteTableBackend
from astromech.tablestore import AuditTableBackend, TableBackend

_WHEN = datetime(2026, 7, 21, 12, 30, 45, 123456, tzinfo=timezone.utc)
RB = "tests.cli_runbook:deploy"
HELLO = "samples.cli.hello:runbook"


def _backend(path: Path, table: str = "astromech") -> SqliteTableBackend:
    backend = SqliteTableBackend(path, table)
    backend.create_table()
    return backend


def _row(**values: object) -> dict[str, object]:
    return {"PartitionKey": "p", "RowKey": "r", **values}


# --------------------------------------------------------------------------- #
# The back end
# --------------------------------------------------------------------------- #


def test_satisfies_both_seams_and_creates_the_folder(tmp_path: Path) -> None:
    path = tmp_path / "a folder" / "#1 %20" / "state.db"
    backend = SqliteTableBackend(path, "astromech")
    table: TableBackend = backend
    audit: AuditTableBackend = backend
    backend.create_table()
    backend.create_table()
    assert path.is_file()
    table.create_entity(_row(n=1))
    assert audit.query_partition("p") == [_row(n=1)]
    assert audit.query_partition("other") == []


def test_the_newest_partitions_are_the_ones_written_to_last(tmp_path: Path) -> None:
    assert SqliteTableBackend(tmp_path / "none.db", "astromech").newest_partitions("a|", 9) == []
    backend = _backend(tmp_path / "s.db")
    for number, key in enumerate(["a|1", "a|2", "ab|1", "A|1", "a|3", "a|1"]):
        backend.create_entity({"PartitionKey": key, "RowKey": str(number)})
    assert backend.newest_partitions("a|", 9) == ["a|1", "a|3", "a|2"]
    assert backend.newest_partitions("a|", 2) == ["a|1", "a|3"]


def test_errors_match_the_azure_adapter(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "s.db")
    with pytest.raises(ResourceNotFoundError):
        backend.get_entity("p", "r")
    with pytest.raises(ResourceNotFoundError):
        backend.replace_entity(_row(n=1), etag="x")
    backend.create_entity(_row(n=1))
    with pytest.raises(ResourceExistsError):
        backend.create_entity(_row(n=2))
    with pytest.raises(ResourceModifiedError):
        backend.replace_entity(_row(n=3), etag="stale")
    assert backend.get_entity("p", "r")[0] == _row(n=1)


@pytest.mark.parametrize("file_exists", [False, True])
def test_a_missing_file_or_table_is_not_found_and_reading_creates_nothing(
    tmp_path: Path, file_exists: bool
) -> None:
    path = tmp_path / "sub" / "s.db"
    if file_exists:
        _backend(path, "another")
    before = path.read_bytes() if file_exists else None
    backend = SqliteTableBackend(path, "astromech")
    with pytest.raises(ResourceNotFoundError):
        backend.get_entity("p", "r")
    with pytest.raises(ResourceNotFoundError):
        backend.query_partition("p")
    with pytest.raises(ResourceNotFoundError):
        backend.create_entity(_row())
    with pytest.raises(ResourceNotFoundError):
        backend.replace_entity(_row(), etag="x")
    if file_exists:
        assert path.read_bytes() == before
    else:
        assert not path.parent.exists()


def test_every_write_gets_a_new_etag(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "s.db")
    backend.create_entity(_row(n=1))
    seen = [backend.get_entity("p", "r")[1]]
    for _ in range(5):
        backend.replace_entity(_row(n=1), etag=seen[-1])  # same values
        seen.append(backend.get_entity("p", "r")[1])
    assert len(set(seen)) == len(seen)
    with pytest.raises(ResourceModifiedError):
        backend.replace_entity(_row(n=2), etag=seen[0])


def test_replace_drops_properties_left_out(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "s.db")
    backend.create_entity(_row(a=1, b=2))
    backend.replace_entity(_row(a=3), etag=backend.get_entity("p", "r")[1])
    assert backend.get_entity("p", "r")[0] == _row(a=3)


def test_values_round_trip_with_their_types(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "s.db")
    values: dict[str, object] = {
        "text": "a'b\"c \u00e9 {\"$datetime\": 1}",
        "one": 1, "zero": 0, "big": 2**62, "yes": True, "no": False,
        "whole": 1.0, "fraction": 0.1, "nothing": None, "when": _WHEN,
        "offset": _WHEN.astimezone(timezone(timedelta(hours=5, minutes=30))),
    }
    backend.create_entity(_row(**values))
    for got in (backend.get_entity("p", "r")[0], backend.query_partition("p")[0]):
        assert got == _row(**values)
        assert {k: type(v) for k, v in got.items()} == {
            k: type(v) for k, v in _row(**values).items()}
        offset = got["offset"]
        assert isinstance(offset, datetime)
        assert offset.utcoffset() == timedelta(hours=5, minutes=30)


class _Power(StrEnum):
    OFF = "off"
    ON = "on"


class _MixedPower(str, Enum):
    OFF = "off"
    ON = "on"


class _Text(str):
    pass


class _Number(int):
    pass


@pytest.mark.parametrize("member", [_Power.ON, _MixedPower.ON])
def test_a_string_enum_is_stored_as_its_plain_string(
    tmp_path: Path, member: str
) -> None:
    backend = _backend(tmp_path / "s.db")
    backend.create_entity(_row(v=member))
    got, etag = backend.get_entity("p", "r")
    assert got == _row(v="on") and type(got["v"]) is str
    backend.replace_entity(_row(v=member), etag=etag)
    assert type(backend.query_partition("p")[0]["v"]) is str


@pytest.mark.parametrize("bad", [
    datetime(2026, 1, 1), b"bytes", [1], {"a": 1}, (1,), object(),
    _Text("x"), _Number(1),
])
def test_other_values_are_refused_on_write(tmp_path: Path, bad: object) -> None:
    backend = _backend(tmp_path / "s.db")
    with pytest.raises(TypeError):
        backend.create_entity(_row(v=bad))
    backend.create_entity(_row(v=1))
    etag = backend.get_entity("p", "r")[1]
    with pytest.raises(TypeError):
        backend.replace_entity(_row(v=bad), etag=etag)
    assert backend.get_entity("p", "r") == (_row(v=1), etag)


def test_keys_and_values_are_bound_not_spliced(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "s.db")
    nasty = "x'; DROP TABLE astromech; --"
    entity: dict[str, object] = {"PartitionKey": nasty, "RowKey": nasty, nasty: nasty}
    backend.create_entity(entity)
    assert backend.query_partition(nasty) == [entity]
    assert backend.query_partition("' OR '1'='1") == []


@pytest.mark.parametrize("name", [
    "ab", "a" * 64, "1abc", "has_underscore", "has-dash", 'a"; DROP', "abc\n",
    "\u00e9tat", "",
])
def test_bad_table_names_are_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        SqliteTableBackend(tmp_path / "s.db", name)


@pytest.mark.parametrize("name", ["abc", "a" * 63, "Table9", "select"])
def test_good_table_names_work(tmp_path: Path, name: str) -> None:
    _backend(tmp_path / "s.db", name).create_entity(_row())


def test_no_connection_is_left_open(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    backend = _backend(path)
    backend.create_entity(_row())
    with pytest.raises(ResourceExistsError):
        backend.create_entity(_row())
    backend.get_entity("p", "r")
    path.unlink()  # Windows refuses while any handle is open


def test_a_relative_path_is_fixed_when_the_backend_is_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    backend = _backend(Path("s.db"))
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    backend.create_entity(_row())
    assert backend.query_partition("p") == [_row()]


def test_an_operation_waits_for_another_writer(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    backend = _backend(path)
    other = sqlite3.connect(path, check_same_thread=False)
    other.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(0.5, other.commit)
    release.start()
    try:
        backend.create_entity(_row())
    finally:
        release.join()
        other.close()
    assert backend.query_partition("p") == [_row()]


def test_racing_threads_replace_the_same_etag_and_one_wins(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    _backend(path).create_entity(_row(winner=-1))
    etag = _backend(path).get_entity("p", "r")[1]
    count = 16
    barrier = threading.Barrier(count)
    results: list[str] = []

    def race(number: int) -> None:
        backend = SqliteTableBackend(path, "astromech")
        barrier.wait()
        try:
            backend.replace_entity(_row(winner=number), etag=etag)
        except ResourceModifiedError:
            results.append("lost")
        except Exception as exc:  # reported by the assertion below
            results.append(repr(exc))
        else:
            results.append(f"won {number}")

    threads = [threading.Thread(target=race, args=(n,)) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [r for r in results if r.startswith("won")]
    assert len(winners) == 1 and results.count("lost") == count - 1, results
    assert winners == [f"won {_backend(path).get_entity('p', 'r')[0]['winner']}"]


def _replace_from_a_process(path: str, etag: str, number: int) -> bool:
    try:
        SqliteTableBackend(path, "astromech").replace_entity(
            _row(winner=number), etag=etag)
    except ResourceModifiedError:
        return False
    return True


@pytest.mark.io
def test_only_one_process_wins_the_same_etag(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    backend = _backend(path)
    backend.create_entity(_row(winner=-1))
    etag = backend.get_entity("p", "r")[1]
    with ProcessPoolExecutor(4, mp_context=multiprocessing.get_context("spawn")) as pool:
        won = list(pool.map(
            _replace_from_a_process, [str(path)] * 8, [etag] * 8, range(8)))
    assert won.count(True) == 1


def test_a_database_that_cannot_be_opened_is_named_and_is_not_a_missing_row(
    tmp_path: Path,
) -> None:
    path = tmp_path / "a-folder"
    path.mkdir()
    backend = SqliteTableBackend(path, "astromech")
    for operation in (
        lambda: backend.get_entity("p", "r"),
        lambda: backend.query_partition("p"),
        lambda: backend.create_entity(_row()),
        lambda: backend.replace_entity(_row(), etag="x"),
        backend.create_table,
    ):
        with pytest.raises(sqlite3.OperationalError) as caught:
            operation()
        assert str(path) in str(caught.value)


def test_a_locked_database_is_named_and_is_not_a_missing_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "s.db"
    backend = _backend(path)
    monkeypatch.setattr("astromech.sqlitestore._BUSY_SECONDS", 0.05)
    other = sqlite3.connect(path)
    try:
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked") as caught:
            backend.get_entity("p", "r")
        assert str(path) in str(caught.value)
    finally:
        other.close()


_NOT_LOCAL = [
    "", "\\\\server\\share\\s.db", "//server/share/s.db", "\\\\?\\C:\\x",
    "/\\server/share/s.db",
]


@pytest.mark.parametrize("path", _NOT_LOCAL)
def test_an_empty_or_network_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="local disk"):
        SqliteTableBackend(path, "astromech")
    assert not list(tmp_path.iterdir())


def test_a_relative_path_in_a_network_folder_is_refused(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr("os.getcwd", lambda: "//server/share")
        with pytest.raises(ValueError, match="local disk"):
            SqliteTableBackend("s.db", "astromech")


# --------------------------------------------------------------------------- #
# The command line
# --------------------------------------------------------------------------- #


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run in an empty folder; `load_runbook` adds it to `sys.path`."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    return tmp_path


def _cli(*argv: str, environ: Mapping[str, str] | None = None) -> tuple[int, str]:
    out = io.StringIO()
    code = main(list(argv), environ=environ or {}, stdout=out)
    return code, out.getvalue()


def _on_sqlite(
    command: str, *extra: str, environ: Mapping[str, str] | None = None
) -> tuple[int, str]:
    return _cli(command, "--runbook", HELLO, "--run-id", "demo-1", "--store", "sqlite",
                *extra, environ=environ)


def test_hello_runs_to_its_gate_is_approved_finishes_and_audits(folder: Path) -> None:
    target = folder / "hello-world.json"
    run = ("run", "--resource", "demo", "--parameter", f"path={target}",
           "--parameter", "value=on")
    code, text = _on_sqlite(*run)
    assert code == 2, text
    assert "waiting for approval at stage apply" in text
    assert (folder / ".astromech" / "state.db").is_file()
    assert ("anyone who can change .astromech/state.db can also change the run's "
            "history.") in text
    assert "the audit trail goes to" not in text
    assert "hash chain" not in text

    code, text = _on_sqlite("approve", "--stage", "apply", "--by", "alice")
    assert code == 0, text
    code, text = _on_sqlite(*run)
    assert code == 0, text
    assert "is done" in text
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "prepared": "yes", "setting": "on", "verified": "yes"}

    code, text = _on_sqlite("audit")
    assert code == 0, text
    assert "approval-recorded [apply] by alice" in text
    assert "Hash chain intact" in text
    trail = json.loads(_on_sqlite("audit", "--json")[1])

    target.unlink()  # a stage that acted again would write it back
    code, text = _on_sqlite(*run)
    assert code == 0, text
    assert not target.exists()
    code, text = _on_sqlite("audit", "--json")
    assert code == 0, text
    assert json.loads(text)["records"] == trail["records"]


def test_refused_parameters_create_no_sqlite_file_or_folder(folder: Path) -> None:
    code, text = _cli("run", "--runbook", "tests.cli_runbook:declared", "--run-id", "1",
                      "--resource", "r", "--store", "sqlite")
    assert code == EXIT_USAGE, text
    assert "missing required parameter(s): region, owner" in text
    assert list(folder.iterdir()) == []


def test_hello_runs_to_the_end_on_its_defaults(folder: Path) -> None:
    run = ("run", "--resource", "demo")
    assert _on_sqlite(*run)[0] == 2
    assert _on_sqlite("approve", "--stage", "apply", "--by", "alice")[0] == 0
    code, text = _on_sqlite(*run)
    assert code == 0, text
    target = folder / "hello-world.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "prepared": "yes", "setting": "on", "verified": "yes"}


def test_hello_declares_its_two_parameters(folder: Path) -> None:
    code, text = _cli("plan", "--runbook", HELLO, "--json")
    assert code == 0, text
    assert [(i["name"], i["required"], i["default"])
            for i in json.loads(text)["parameters"]] == [
        ("path", False, "hello-world.json"), ("value", False, "on")]


def test_the_store_and_path_can_come_from_the_environment(folder: Path) -> None:
    environ = {"ASTROMECH_STORE": "sqlite", "ASTROMECH_SQLITE_PATH": "mine/x.db"}
    code, text = _cli("run", "--runbook", RB, "--run-id", "1", "--resource", "r",
                      environ=environ)
    assert code == 2, text
    assert (folder / "mine" / "x.db").is_file()
    assert not (folder / ".astromech").exists()


# `audit` on a missing table is an error on Azure too, hence its exit 3.
@pytest.mark.parametrize(("command", "expected"), [("status", EXIT_USAGE), ("audit", 3)])
def test_reading_a_wrong_path_creates_nothing(
    folder: Path, command: str, expected: int
) -> None:
    code, text = _on_sqlite(command, "--sqlite-path", "wrong/x.db")
    assert code == expected, text
    assert not (folder / "wrong").exists()


@pytest.mark.parametrize("argv", [
    ("approve", "--stage", "apply", "--by", "alice"),
    ("repin", "--by", "alice", "--reason", "reviewed"),
    ("reopen", "--stage", "apply", "--by", "alice", "--reason", "checked"),
], ids=["approve", "repin", "reopen"])
def test_changing_a_run_at_a_wrong_path_creates_nothing(
    folder: Path, argv: tuple[str, ...]
) -> None:
    code, text = _on_sqlite(*argv, "--sqlite-path", "wrong/x.db")
    assert code == EXIT_USAGE, text
    assert "no run 'demo-1' of runbook 'hello'" in text
    assert not (folder / "wrong").exists()


def test_a_file_audit_trail_works_and_is_warned_about(folder: Path) -> None:
    code, text = _cli("run", "--runbook", RB, "--run-id", "1", "--resource", "r",
                      "--store", "sqlite", "--audit-store", "file",
                      "--audit-file", "trail.jsonl")
    assert code == 2, text
    assert (folder / "trail.jsonl").is_file()
    assert ("anyone who can change trail.jsonl can also change the run's "
            "history.") in text
    assert "--audit-store blob" not in text


def test_a_file_audit_trail_in_a_missing_folder_is_created(folder: Path) -> None:
    code, text = _on_sqlite("run", "--resource", "r", "--audit-store", "file",
                            "--audit-file", "logs/deeper/trail.jsonl")
    assert code == 2, text
    assert "waiting for approval at stage apply" in text
    assert (folder / "logs" / "deeper" / "trail.jsonl").is_file()


def test_the_table_warning_does_not_point_at_blob(folder: Path) -> None:
    code, text = _cli("run", "--runbook", RB, "--run-id", "1", "--resource", "r",
                      "--store", "sqlite")
    assert code == 2, text
    assert ("anyone who can change .astromech/state.db can also change the run's "
            "history.") in text
    assert "blob" not in text


@pytest.mark.parametrize(("extra", "environ", "expected"), [
    (("--approvals-table", "Astromech"), {}, "table of their own"),
    (("--audit-table", "ASTROMECH"), {}, "table of their own"),
    (("--audit-table", "astromechapprovals"), {}, "table of their own"),
    (("--table-name", "bad_name"), {}, "bad_name"),
    (("--approvals-table", "x"), {}, "'x'"),
    (("--audit-table", "1abc"), {}, "1abc"),
    (("--audit-store", "blob"), {}, "--audit-store blob"),
    ((), {"ASTROMECH_AUDIT_STORE": "blob"}, "--audit-store blob"),
    (("--table-endpoint", "https://t.example.test"), {}, "--table-endpoint"),
    ((), {"ASTROMECH_TABLE_ENDPOINT": "https://t.example.test"},
     "ASTROMECH_TABLE_ENDPOINT"),
    (("--table-connection-string", "UseDevelopmentStorage=true"), {},
     "--table-connection-string"),
    ((), {"ASTROMECH_TABLE_CONNECTION_STRING": "UseDevelopmentStorage=true"},
     "ASTROMECH_TABLE_CONNECTION_STRING"),
])
def test_sqlite_usage_errors(
    folder: Path, extra: tuple[str, ...], environ: dict[str, str], expected: str
) -> None:
    code, text = _on_sqlite("status", *extra, environ=environ)
    assert code == EXIT_USAGE, text
    assert expected in text
    assert not (folder / ".astromech").exists()


@pytest.mark.parametrize("path", _NOT_LOCAL)
@pytest.mark.parametrize("by_environment", [False, True])
def test_an_empty_or_network_path_is_a_usage_error(
    folder: Path, path: str, by_environment: bool
) -> None:
    if by_environment:
        code, text = _on_sqlite("approve", "--stage", "apply", "--by", "alice",
                                environ={"ASTROMECH_SQLITE_PATH": path})
    else:
        code, text = _on_sqlite("approve", "--stage", "apply", "--by", "alice",
                                "--sqlite-path", path)
    assert code == EXIT_USAGE, text
    assert "local disk" in text
    assert not list(folder.iterdir())


@pytest.mark.parametrize("value", ["tabel", "Table", "FILE", ""])
def test_an_unknown_audit_store_in_the_environment_is_refused(
    folder: Path, value: str
) -> None:
    code, text = _on_sqlite("approve", "--stage", "apply", "--by", "alice",
                            environ={"ASTROMECH_AUDIT_STORE": value})
    assert code == EXIT_USAGE, text
    assert "ASTROMECH_AUDIT_STORE must be table or file" in text
    assert not list(folder.iterdir())


class _Switch:
    """A handler whose states are string enums, held in memory."""

    def __init__(self, states: type[_Power] | type[_MixedPower]) -> None:
        self.states = states
        self.on = False
        self.acts = 0

    def observe(self, ctx: StageContext) -> str:
        return self.states.ON if self.on else self.states.OFF

    def desired(self, ctx: StageContext) -> str | None:
        return self.states.ON

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        self.on = True
        self.acts += 1
        return None


_SWITCHES = {"str_enum": _Switch(_Power), "mixed_enum": _Switch(_MixedPower)}
str_enum, mixed_enum = (
    Runbook(name.replace("_", "-"),
            [(Stage("apply", Reversibility.IRREVERSIBLE, gated=True), handler)])
    for name, handler in _SWITCHES.items()
)


@pytest.mark.parametrize("name", list(_SWITCHES))
def test_an_irreversible_stage_reporting_a_string_enum_finishes(
    folder: Path, name: str
) -> None:
    switch = _SWITCHES[name]
    switch.on, switch.acts = False, 0
    common = ("--runbook", f"{__name__}:{name}", "--run-id", "1", "--store", "sqlite")
    code, text = _cli("run", *common, "--resource", "r")
    assert code == 2, text
    code, text = _cli("approve", *common, "--stage", "apply", "--by", "alice")
    assert code == 0, text
    code, text = _cli("run", *common, "--resource", "r")
    assert code == 0, text
    assert switch.acts == 1
    code, text = _cli("audit", *common)
    assert code == 0 and "Hash chain intact" in text, text


def test_an_unknown_store_in_the_environment_is_refused(folder: Path) -> None:
    code, text = _cli("status", "--runbook", RB, "--run-id", "1",
                      environ={"ASTROMECH_STORE": "sqllite"})
    assert code == EXIT_USAGE and "ASTROMECH_STORE" in text


@pytest.mark.parametrize(("argv", "environ", "expected"), [
    ((), {}, ("azure", "blob")),
    (("--store", "azure"), {}, ("azure", "blob")),
    (("--store", "sqlite"), {}, ("sqlite", "table")),
    ((), {"ASTROMECH_STORE": "sqlite"}, ("sqlite", "table")),
    (("--store", "sqlite", "--audit-store", "file"), {}, ("sqlite", "file")),
    (("--store", "sqlite", "--audit-store", "blob"), {}, ("sqlite", "blob")),
    (("--store", "sqlite"), {"ASTROMECH_AUDIT_STORE": "file"}, ("sqlite", "file")),
])
def test_the_audit_store_default_follows_the_store(
    argv: tuple[str, ...], environ: dict[str, str], expected: tuple[str, str]
) -> None:
    seen: list[tuple[str, str]] = []

    def factory(args: argparse.Namespace, env: Mapping[str, str]) -> Services:
        seen.append((args.store, args.audit_store))
        raise RuntimeError("enough")

    main(["status", "--runbook", RB, "--run-id", "1", *argv],
         services_factory=factory, environ=environ, stdout=io.StringIO())
    assert seen == [expected]


def test_sqlite_services_identity_and_storage(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "pat")

    def services(*extra: str) -> Services:
        args = build_parser({}).parse_args(
            ["status", "--store", "sqlite", "--audit-store", "table", *extra])
        return sqlite_services(args, {})

    svc = services()
    assert svc.workload_identity == "pat (local: not verified)"
    assert svc.runner_can_approve() is False
    labelled = services("--workload-identity", "laptop")
    assert labelled.workload_identity == "laptop (local: not verified)"

    def tables() -> set[str]:
        connection = sqlite3.connect(folder / ".astromech" / "state.db")
        try:
            return {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            connection.close()

    svc.ensure_storage()
    assert tables() == {"astromech", "astromechaudit"}
    svc.ensure_storage(approvals=True)
    assert tables() == {"astromech", "astromechaudit", "astromechapprovals"}
    services("--sqlite-path", "other.db").ensure_storage(approvals=True)
    connection = sqlite3.connect(folder / "other.db")
    try:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master "
                                                      "WHERE type = 'table'")}
    finally:
        connection.close()
    assert names == {"astromechaudit", "astromechapprovals"}


def test_a_file_made_while_it_is_being_opened_is_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.db"
    connect = sqlite3.connect

    def another_run_makes_it(*args: Any, **options: Any) -> Any:
        try:
            return connect(*args, **options)
        except sqlite3.OperationalError:
            path.touch()
            raise

    monkeypatch.setattr(sqlite3, "connect", another_run_makes_it)
    with pytest.raises(ResourceNotFoundError):
        SqliteTableBackend(path, "runs").get_entity("a", "b")
