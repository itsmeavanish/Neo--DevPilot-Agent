"""
Phone-session repository.

A Phone session is the revocable per-phone credential bound to exactly one
Device, issued after a successful pairing. This module stores and checks the
sessions; the pairing handshake that issues them (#27) and the route
authorisation that consumes them (#28) are built on top of it.

The session token is stored as its SHA-256 hash only. The repository speaks
in hashes — `create` takes one, `lookup` takes one — so the plaintext never
has a reason to enter this module, and the `PhoneSession` records it returns
do not carry the hash either: nothing that lists sessions can leak one.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from jarvis.storage.columns import decode_timestamp, encode_timestamp, utcnow
from jarvis.storage.database import Database

__all__ = ["PhoneSession", "PhoneSessionRepository"]

_SELECT = """
SELECT id, device_id, phone_name, created_at, expires_at, last_seen_at, revoked_at
  FROM phone_sessions
"""


@dataclass(frozen=True)
class PhoneSession:
    """One stored session. Timestamps are timezone-aware UTC."""
    id: str
    device_id: str
    phone_name: str
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    revoked_at: datetime | None = None


class PhoneSessionRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        device_id: str,
        *,
        token_hash: str,
        ttl: timedelta,
        phone_name: str = "unknown",
        now: datetime | None = None,
    ) -> PhoneSession:
        """
        Store a session for `device_id` and return it.

        `token_hash` is `hash_token(token)` of the token sent to the phone;
        the session is valid from `now` (default: now) until `now + ttl`.
        """
        if not token_hash:
            raise ValueError("token_hash is required — pass hash_token(token)")
        if ttl <= timedelta(0):
            raise ValueError(f"ttl must be positive, got {ttl!r}")
        created_at = now or utcnow()
        session = PhoneSession(
            id=uuid.uuid4().hex,
            device_id=device_id.upper(),
            phone_name=phone_name or "unknown",
            created_at=created_at,
            expires_at=created_at + ttl,
            last_seen_at=created_at,
        )
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO phone_sessions
                    (id, device_id, token_hash, phone_name, created_at, expires_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.id,
                    session.device_id,
                    token_hash,
                    session.phone_name,
                    encode_timestamp(session.created_at),
                    encode_timestamp(session.expires_at),
                    encode_timestamp(session.last_seen_at),
                ),
            )
        return session

    def lookup(self, token_hash: str, *, now: datetime | None = None) -> PhoneSession | None:
        """
        The live session for a token hash, or None.

        "Live" is the whole point of this method and is enforced here, not left
        to callers: a revoked or expired session is never returned, so a
        caller cannot forget to check.
        """
        now_text = encode_timestamp(now or utcnow())
        with self._db.connection() as conn:
            row = conn.execute(
                _SELECT + "WHERE token_hash = ? AND revoked_at IS NULL AND expires_at > ?",
                (token_hash, now_text),
            ).fetchone()
        return _session(row) if row else None

    def list_for_device(self, device_id: str) -> list[PhoneSession]:
        """Every session ever issued for the device, oldest first — including
        revoked and expired ones, so a caller can show the history."""
        with self._db.connection() as conn:
            rows = conn.execute(
                _SELECT + "WHERE device_id = ? ORDER BY created_at, id",
                (device_id.upper(),),
            ).fetchall()
        return [_session(row) for row in rows]

    def revoke(self, session_id: str, *, now: datetime | None = None) -> bool:
        """Revoke a session. False if it was already revoked or never existed."""
        with self._db.transaction() as conn:
            changed = conn.execute(
                "UPDATE phone_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (encode_timestamp(now or utcnow()), session_id),
            ).rowcount
        return changed == 1

    def touch(self, session_id: str, *, now: datetime | None = None) -> bool:
        """Record that a live session was just used. False if it is not live."""
        with self._db.transaction() as conn:
            changed = conn.execute(
                """
                UPDATE phone_sessions SET last_seen_at = ?
                 WHERE id = ? AND revoked_at IS NULL AND expires_at > ?
                """,
                (
                    encode_timestamp(now or utcnow()),
                    session_id,
                    encode_timestamp(now or utcnow()),
                ),
            ).rowcount
        return changed == 1

    def expire(self, *, now: datetime | None = None) -> int:
        """
        Delete every session past its expiry and return how many.

        Housekeeping, not a safety check — `lookup` already refuses an expired
        session — this only keeps the table from growing without bound.
        """
        with self._db.transaction() as conn:
            deleted = conn.execute(
                "DELETE FROM phone_sessions WHERE expires_at <= ?",
                (encode_timestamp(now or utcnow()),),
            ).rowcount
        return deleted


def _session(row) -> PhoneSession:
    return PhoneSession(
        id=row["id"],
        device_id=row["device_id"],
        phone_name=row["phone_name"],
        created_at=decode_timestamp(row["created_at"]),
        expires_at=decode_timestamp(row["expires_at"]),
        last_seen_at=decode_timestamp(row["last_seen_at"]),
        revoked_at=decode_timestamp(row["revoked_at"]) if row["revoked_at"] else None,
    )
