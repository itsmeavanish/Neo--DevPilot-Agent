"""
Column encodings for the persistent store.

How domain values are written to table columns, and read back. Every module
that touches SQLite goes through these helpers so a value has exactly one
on-disk form.
"""

from __future__ import annotations

from datetime import datetime, timezone

__all__ = ["utcnow", "encode_timestamp", "decode_timestamp"]


def utcnow() -> datetime:
    """The current instant, timezone-aware UTC."""
    return datetime.now(timezone.utc)


def encode_timestamp(value: datetime) -> str:
    """
    ISO-8601 text in UTC, always the same width:
    ``2026-12-27T10:15:30.123456+00:00``.

    Fixed width is a contract, not a nicety: with every stamp the same length
    and in UTC, plain text comparison in SQL (``expires_at > ?``) is time
    comparison. A naive datetime is taken as UTC.
    """
    utc = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return utc.replace(tzinfo=None).isoformat(timespec="microseconds") + "+00:00"


def decode_timestamp(text: str) -> datetime:
    """Inverse of `encode_timestamp`. Always returns a timezone-aware UTC datetime."""
    value = datetime.fromisoformat(text)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
