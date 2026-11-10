from __future__ import annotations

import pytest

from astromech.tablekeys import (
    KeyTooLongError,
    decode_key_segment,
    encode_key_segment,
)

# Characters Azure Table Storage forbids in PartitionKey / RowKey.
_FORBIDDEN = ["/", "\\", "#", "?", "\t", "\n", "\r", "\x00", "\x1f", "\x7f"]


def test_forbidden_char_is_encoded_out() -> None:
    encoded = encode_key_segment("a/b")
    assert "/" not in encoded
    assert decode_key_segment(encoded) == "a/b"


def test_encoding_is_reversible_for_azure_resource_id() -> None:
    rid = (
        "/subscriptions/0000/resourceGroups/rg-1/providers/"
        "Example.Provider/things/srv#1?x=1"
    )
    assert decode_key_segment(encode_key_segment(rid)) == rid


def test_encoded_output_contains_no_forbidden_chars() -> None:
    raw = "".join(_FORBIDDEN) + "normal-text_09"
    encoded = encode_key_segment(raw)
    for ch in _FORBIDDEN:
        assert ch not in encoded
    assert decode_key_segment(encoded) == raw


def test_percent_escape_char_itself_round_trips() -> None:
    # The escape character must itself be escaped or decoding is ambiguous.
    raw = "100%/done"
    assert decode_key_segment(encode_key_segment(raw)) == raw


def test_distinct_inputs_never_collide() -> None:
    # Reversibility guarantees injectivity: no two ledger keys map to one row.
    a = encode_key_segment("run|5|res")
    b = encode_key_segment("run|5|res ")  # trailing space
    assert a != b


def test_empty_string_round_trips() -> None:
    assert decode_key_segment(encode_key_segment("")) == ""


def test_over_length_segment_is_rejected() -> None:
    with pytest.raises(KeyTooLongError):
        encode_key_segment("x" * 1025)
