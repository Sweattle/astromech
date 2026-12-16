"""`can_write_table`: can the signed-in identity write to a table?"""

from __future__ import annotations

import pytest
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
)

from astromech.tablestore import PROBE_PARTITION, can_write_table


def _http(status: int) -> HttpResponseError:
    error = HttpResponseError(message=f"HTTP {status}")
    error.status_code = status
    return error


class FakeClient:
    """Answers the probe's three calls from a script of errors."""

    def __init__(self, *, insert: list[Exception | None],
                 create: Exception | None = None) -> None:
        self._insert = list(insert)
        self._create = create
        self.rows: dict[tuple[str, str], dict[str, object]] = {}
        self.tables_created = 0

    def create_entity(self, entity: dict[str, object]) -> object:
        error = self._insert.pop(0)
        if error is not None:
            raise error
        self.rows[(str(entity["PartitionKey"]), str(entity["RowKey"]))] = entity
        return {}

    def delete_entity(self, partition_key: str, row_key: str) -> object:
        del self.rows[(partition_key, row_key)]
        return None

    def create_table(self) -> object:
        self.tables_created += 1
        if self._create is not None:
            raise self._create
        return None


def test_a_writer_is_found_and_its_probe_row_is_removed() -> None:
    client = FakeClient(insert=[None])
    assert can_write_table(client) is True
    assert client.rows == {}


def test_a_reader_gets_403_and_cannot_write() -> None:
    assert can_write_table(FakeClient(insert=[_http(403)])) is False


def test_a_missing_table_it_can_create_means_it_can_write() -> None:
    client = FakeClient(insert=[ResourceNotFoundError("no table"), None])
    assert can_write_table(client) is True
    assert client.tables_created == 1


def test_a_missing_table_it_cannot_create_means_it_cannot_write() -> None:
    client = FakeClient(insert=[ResourceNotFoundError("no table")], create=_http(403))
    assert can_write_table(client) is False


def test_a_table_made_by_someone_else_in_between_is_still_probed() -> None:
    client = FakeClient(insert=[ResourceNotFoundError("no table"), _http(403)],
                        create=ResourceExistsError("exists"))
    assert can_write_table(client) is False


@pytest.mark.parametrize("status", [401, 500, 503])
def test_any_other_answer_stops_rather_than_guessing(status: int) -> None:
    with pytest.raises(HttpResponseError):
        can_write_table(FakeClient(insert=[_http(status)]))


def test_the_probe_row_lives_where_no_approval_can() -> None:
    assert PROBE_PARTITION.startswith("@")
