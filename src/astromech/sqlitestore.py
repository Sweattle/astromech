"""One local SQLite file as the table back end, for use without a storage account.

`SqliteTableBackend` satisfies the same two seams as the Azure adapter
(`TableBackend` and `AuditTableBackend` in ``tablestore``) and raises the same
`azure.core.exceptions` types, so the stores on top of it are the very ones used
with Azure Table Storage and behave the same way.

It is for one person on one machine: anyone who can write the file can change
anything in it. Keep the file on a local disk, not a network share.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from enum import Enum
from pathlib import Path
from uuid import uuid4

from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)

# The names Azure accepts for a table. A table name cannot be a bound parameter,
# so nothing else may reach the SQL text.
_TABLE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{2,62}")

# How long one operation waits for another writer to finish before it fails.
_BUSY_SECONDS = 30.0

# JSON has no datetime; this marks one. No stored value can be a JSON object
# otherwise, so the marker is unambiguous.
_DATETIME = "$datetime"

_KEYS = ("PartitionKey", "RowKey")


def _local_path(path: str | Path) -> Path:
    """`path` made absolute, refusing an empty one and a network or device one."""
    given = os.fspath(path)
    if given:
        # Also the absolute form: a relative path in a network folder is one.
        absolute = Path(given).absolute()
        if not any(text.replace("\\", "/").startswith("//")
                   for text in (given, str(absolute))):
            return absolute
    raise ValueError(
        f"cannot keep the SQLite store at {given!r}: use a path on a local disk")


def _encode(entity: dict[str, object]) -> str:
    """The row's properties as JSON, refusing what would not read back the same."""
    properties: dict[str, object] = {}
    for name, value in entity.items():
        if name in _KEYS:
            continue
        # A string enum (a handler's state, say) is stored as its string.
        if isinstance(value, str) and isinstance(value, Enum):
            value = value.value
        # Exact types: a subclass would come back as its base class.
        if value is None or type(value) in (str, int, float, bool):
            properties[name] = value
        elif type(value) is datetime and value.utcoffset() is not None:
            properties[name] = {_DATETIME: value.isoformat()}
        else:
            kind = ("naive datetime" if type(value) is datetime
                    else type(value).__name__)
            raise TypeError(f"cannot store property {name!r}: {kind}")
    return json.dumps(properties)


def _decode(partition_key: str, row_key: str, text: str) -> dict[str, object]:
    entity: dict[str, object] = {"PartitionKey": partition_key, "RowKey": row_key}
    for name, value in json.loads(text).items():
        entity[name] = (datetime.fromisoformat(value[_DATETIME])
                        if isinstance(value, dict) else value)
    return entity


class SqliteTableBackend:
    """`TableBackend` and `AuditTableBackend` over one table in a SQLite file.

    Each operation opens its own connection and closes it again, so one object
    can be shared between threads (the lease heartbeat has its own) and no open
    handle keeps the file locked on Windows. Only `create_table` may create the
    file: reading a wrong path must not leave an empty database behind.
    """

    def __init__(self, path: str | Path, table: str) -> None:
        if not _TABLE_NAME.fullmatch(table):
            raise ValueError(
                f"table name {table!r} must be 3 to 63 letters and digits, "
                "starting with a letter")
        # Fixed now, so a later change of directory cannot move the store.
        self._path = _local_path(path)
        self._table = f'"{table}"'

    def _connect(self, mode: str) -> sqlite3.Connection:
        # Look first. After a failed open is too late: another run may have just
        # made the file, and then a missing file would look like a broken one.
        if mode == "rw" and not self._path.exists():
            raise ResourceNotFoundError(f"no SQLite file at {self._path}")
        # The URI form is what lets an open refuse to create the file.
        uri = f"{self._path.as_uri()}?mode={mode}"
        try:
            return sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS)
        except sqlite3.OperationalError as exc:
            raise self._naming_path(exc) from exc

    def _naming_path(self, exc: sqlite3.OperationalError) -> sqlite3.OperationalError:
        """The same error, saying which file. It stays an `OperationalError`: a
        locked or unreadable file must never look like a missing row."""
        return sqlite3.OperationalError(f"SQLite database {self._path}: {exc}")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """One committed (or rolled back) transaction on an existing table."""
        connection = self._connect("rw")
        try:
            with connection:
                yield connection
        except sqlite3.OperationalError as exc:
            if str(exc).startswith("no such table"):
                raise ResourceNotFoundError(
                    f"no table {self._table} in {self._path}") from exc
            raise self._naming_path(exc) from exc
        finally:
            connection.close()

    def create_table(self) -> None:
        """Create the file, its folder and the table; harmless if they exist."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect("rwc")
        try:
            with connection:
                connection.execute(
                    f"CREATE TABLE IF NOT EXISTS {self._table} ("
                    "partition_key TEXT NOT NULL, row_key TEXT NOT NULL, "
                    "etag TEXT NOT NULL, properties TEXT NOT NULL, "
                    "PRIMARY KEY (partition_key, row_key))")
        except sqlite3.OperationalError as exc:
            raise self._naming_path(exc) from exc
        finally:
            connection.close()

    def create_entity(self, entity: dict[str, object]) -> None:
        partition_key, row_key = str(entity["PartitionKey"]), str(entity["RowKey"])
        properties = _encode(entity)
        with self._transaction() as connection:
            try:
                connection.execute(
                    f"INSERT INTO {self._table} "
                    "(partition_key, row_key, etag, properties) VALUES (?, ?, ?, ?)",
                    (partition_key, row_key, uuid4().hex, properties))
            except sqlite3.IntegrityError as exc:
                raise ResourceExistsError(
                    f"entity {(partition_key, row_key)} already exists") from exc

    def get_entity(
        self, partition_key: str, row_key: str
    ) -> tuple[dict[str, object], str]:
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT properties, etag FROM {self._table} "
                "WHERE partition_key = ? AND row_key = ?",
                (partition_key, row_key)).fetchone()
        if row is None:
            raise ResourceNotFoundError(f"entity {(partition_key, row_key)} absent")
        return _decode(partition_key, row_key, row[0]), str(row[1])

    def query_partition(self, partition_key: str) -> list[dict[str, object]]:
        with self._transaction() as connection:
            rows = connection.execute(
                f"SELECT row_key, properties FROM {self._table} "
                "WHERE partition_key = ?", (partition_key,)).fetchall()
        return [_decode(partition_key, row_key, text) for row_key, text in rows]

    def newest_partitions(self, prefix: str, most: int) -> list[str]:
        """Up to `most` partition keys that begin with `prefix`, the one written
        to last first. Only for rows that are never deleted. Empty if there is
        no such table yet."""
        try:
            with self._transaction() as connection:
                rows = connection.execute(
                    f"SELECT partition_key FROM {self._table} "
                    "WHERE substr(partition_key, 1, ?) = ? "
                    "GROUP BY partition_key ORDER BY MAX(rowid) DESC LIMIT ?",
                    (len(prefix), prefix, most)).fetchall()
        except ResourceNotFoundError:
            return []
        return [str(row[0]) for row in rows]

    def replace_entity(self, entity: dict[str, object], *, etag: str) -> None:
        partition_key, row_key = str(entity["PartitionKey"]), str(entity["RowKey"])
        properties = _encode(entity)
        with self._transaction() as connection:
            # The ETag test is part of the UPDATE, so the database itself does
            # the compare-and-set; the write lock it takes is still held when
            # a miss is explained below.
            changed = connection.execute(
                f"UPDATE {self._table} SET etag = ?, properties = ? "
                "WHERE partition_key = ? AND row_key = ? AND etag = ?",
                (uuid4().hex, properties, partition_key, row_key, etag)).rowcount
            if changed:
                return
            found = connection.execute(
                f"SELECT 1 FROM {self._table} "
                "WHERE partition_key = ? AND row_key = ?",
                (partition_key, row_key)).fetchone()
            if found is None:
                raise ResourceNotFoundError(
                    f"entity {(partition_key, row_key)} absent")
            raise ResourceModifiedError(
                f"etag mismatch for {(partition_key, row_key)}")
