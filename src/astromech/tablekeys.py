"""Canonical, reversible encoding of arbitrary strings into Azure Table
PartitionKey / RowKey segments.

Azure Table Storage forbids ``/ \\ # ?`` and control characters (U+0000-U+001F,
U+007F-U+009F) in ``PartitionKey`` / ``RowKey``, and caps each at 1 KiB. A
ledger key embeds an Azure resource id, which routinely contains ``/`` and can
carry ``#`` / ``?``. This module percent-escapes exactly the unsafe characters
(and the ``%`` escape char itself) so encoding is **deterministic and
reversible** -- and reversibility guarantees **injectivity**: two distinct
inputs can never collide onto one stored row (which would mis-fence or
mis-replay an operation). See ``docs/core-spine-components.md``.
"""

from __future__ import annotations

# Azure Table's hard limit for a single key segment.
_MAX_KEY_LEN = 1024

# Escape char first so it is always re-escaped, then Table's forbidden set.
_ESCAPE = "%"
_FORBIDDEN: frozenset[str] = frozenset(
    {_ESCAPE, "/", "\\", "#", "?"}
    | {chr(c) for c in range(0x00, 0x20)}
    | {chr(c) for c in range(0x7F, 0xA0)}
)


class KeyEncodingError(Exception):
    """Base class for Table key-encoding failures."""


class KeyTooLongError(KeyEncodingError):
    """Encoded segment exceeds Azure Table's 1 KiB key limit."""


def encode_key_segment(value: str) -> str:
    """Encode `value` into an Azure-Table-safe, reversible key segment.

    Args:
        value: Any string (e.g. a `run_id`, `stage|resource_id`, or full
            Azure resource id).

    Returns:
        A string containing only Table-legal key characters, from which
        `decode_key_segment` recovers `value` exactly.

    Raises:
        KeyTooLongError: If the encoded form exceeds 1024 characters.
    """
    out: list[str] = []
    for ch in value:
        if ch in _FORBIDDEN:
            out.append(f"{_ESCAPE}{ord(ch):02X}")
        else:
            out.append(ch)
    encoded = "".join(out)
    if len(encoded) > _MAX_KEY_LEN:
        raise KeyTooLongError(
            f"encoded key segment is {len(encoded)} chars (max {_MAX_KEY_LEN})"
        )
    return encoded


def decode_key_segment(encoded: str) -> str:
    """Inverse of `encode_key_segment`; recovers the original string exactly."""
    out: list[str] = []
    i = 0
    n = len(encoded)
    while i < n:
        ch = encoded[i]
        if ch == _ESCAPE:
            out.append(chr(int(encoded[i + 1 : i + 3], 16)))
            i += 3
        else:
            out.append(ch)
            i += 1
    return "".join(out)
