"""
Column encodings for the persistent store.

How domain values are written to table columns, and read back. Every module
that touches SQLite goes through these helpers so a value has exactly one
on-disk form.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

__all__ = [
    "ABSENT_TOKEN_HASH",
    "as_hostname",
    "as_utc",
    "hash_token",
    "utcnow",
    "encode_timestamp",
    "decode_timestamp",
]

#: What a token is checked against when there is no stored hash to check it
#: against — an unknown device, an unknown session. The same 64 characters a
#: real hash has, so `secrets.compare_digest` does the same constant-time work
#: whether or not anything was found. Callers still treat "nothing found" as
#: a failure; this only makes that failure cost the same.
ABSENT_TOKEN_HASH = "0" * 64


def hash_token(token: str) -> str:
    """
    What a secret is stored as: its SHA-256 hex digest. One-way, so a leaked
    database file yields no usable credential. The same function serves device
    tokens and the secret inside a phone-session token, so there is one hashing
    scheme to reason about (a legacy JSON import verifies against the same
    hashes it wrote).
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def utcnow() -> datetime:
    """The current instant, timezone-aware UTC."""
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """`value` as a timezone-aware UTC datetime. A naive value is taken as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def as_hostname(value: object) -> str:
    """
    A device hostname as the text its column holds.

    A hostname arrives in a registration message — or in the legacy JSON — in
    whatever shape the sender put there: a number, a list, null. All of them
    are accepted and none is recorded as "no hostname".
    """
    if value is None or value == "":
        return "unknown"
    return value if isinstance(value, str) else str(value)


def encode_timestamp(value: datetime) -> str:
    """
    ISO-8601 text in UTC, always the same width:
    ``2026-12-27T10:15:30.123456+00:00``.

    Fixed width is a contract, not a nicety: with every stamp the same length
    and in UTC, plain text comparison in SQL (``expires_at > ?``) is time
    comparison.
    """
    return as_utc(value).replace(tzinfo=None).isoformat(timespec="microseconds") + "+00:00"


def decode_timestamp(text: str) -> datetime:
    """Inverse of `encode_timestamp`. Always returns a timezone-aware UTC datetime."""
    return as_utc(datetime.fromisoformat(text))
