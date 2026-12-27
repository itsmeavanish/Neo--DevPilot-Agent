"""
Column encodings for the persistent store.

How domain values are written to table columns, and read back. Every module
that touches SQLite goes through these helpers so a value has exactly one
on-disk form.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

__all__ = ["as_utc", "hash_token", "utcnow", "encode_timestamp", "decode_timestamp"]


def hash_token(token: str) -> str:
    """
    What a secret is stored as: its SHA-256 hex digest. One-way, so a leaked
    database file yields no usable credential. The same function serves device
    tokens and phone-session tokens, so there is one hashing scheme to reason
    about (a legacy JSON import verifies against the same hashes it wrote).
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
