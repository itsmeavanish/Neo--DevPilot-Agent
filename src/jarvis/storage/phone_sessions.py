"""
Phone-session repository.

A Phone session is the revocable per-phone credential bound to exactly one
Device, issued after a successful pairing. This module stores and checks the
sessions; the pairing handshake that issues them (#27) and the route
authorization that consumes them (#28) are built on top of it.

The session token
-----------------
A session token is ``<session id>.<secret>``: the id of its row, and a
256-bit secret. The phone holds the token; the database holds only the
SHA-256 hash of the secret. `create` hands the token back exactly once and
`lookup` takes the token itself — never a hash — so there is no way to put a
pre-hashed (or unhashed) value into the store by mistake, and none to get one
back out: the `PhoneSession` records returned here carry neither the secret
nor its hash.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from jarvis.core.identifiers import normalize_device_id
from jarvis.security.redact import register_secret
from jarvis.storage.columns import (
    ABSENT_TOKEN_HASH,
    as_utc,
    decode_timestamp,
    encode_timestamp,
    hash_token,
    utcnow,
)
from jarvis.storage.database import Database

__all__ = ["IssuedPhoneSession", "PhoneSession", "PhoneSessionRepository"]

_TOKEN_SEPARATOR = "."

_SELECT = """
SELECT id, device_id, phone_name, created_at, expires_at, last_seen_at, revoked_at
  FROM phone_sessions
"""

_SELECT_FOR_LOOKUP = """
SELECT id, device_id, phone_name, created_at, expires_at, last_seen_at, revoked_at, token_hash
  FROM phone_sessions
 WHERE id = ?
"""


@dataclass(frozen=True)
class PhoneSession:
    """One stored session. Timestamps are timezone-aware UTC. It carries
    neither the token nor its hash — see the module docstring."""
    id: str
    device_id: str
    phone_name: str
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    revoked_at: datetime | None = None

    def is_live(self, at: datetime) -> bool:
        """Usable at `at`: neither revoked nor past expiry."""
        return self.revoked_at is None and at < self.expires_at


@dataclass(frozen=True)
class IssuedPhoneSession:
    """What `create` hands back: the stored session, and its token — the only
    moment the token exists anywhere."""
    session: PhoneSession
    token: str


def _split_token(token: object) -> tuple[str, str] | None:
    """A token as ``(session id, secret)``; None if it is not shaped like one."""
    if not isinstance(token, str):
        return None
    session_id, separator, secret = token.partition(_TOKEN_SEPARATOR)
    if not separator or not session_id or not secret:
        return None
    return session_id, secret


def _stamp(now: datetime | None) -> str:
    """`now` (the clock by default) in column form."""
    return encode_timestamp(now or utcnow())


class PhoneSessionRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        device_id: str,
        *,
        ttl: timedelta,
        phone_name: str = "unknown",
        now: datetime | None = None,
        token: str | None = None,
    ) -> IssuedPhoneSession:
        """
        Store a session for `device_id` and hand back its token — the only time
        the token exists.

        The token is minted here unless a raw `token` (shaped
        ``<session id>.<secret>``) is supplied; only the hash of its secret is
        stored either way. The session is valid from `now` (default: now)
        until `now + ttl`.
        """
        if ttl <= timedelta(0):
            raise ValueError(f"ttl must be positive, got {ttl!r}")
        did = normalize_device_id(device_id)
        if not did:
            raise ValueError("device_id is required — a Phone session is bound to one Device")
        if token is None:
            token = f"{uuid.uuid4().hex}{_TOKEN_SEPARATOR}{secrets.token_urlsafe(32)}"
        parsed = _split_token(token)
        if parsed is None:
            raise ValueError(
                "A session token is '<session id>.<secret>' with both halves. "
                "Pass the raw token — never a hash."
            )
        session_id, secret = parsed
        created_at = as_utc(now) if now is not None else utcnow()
        session = PhoneSession(
            id=session_id,
            device_id=did,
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
                    hash_token(secret),
                    session.phone_name,
                    encode_timestamp(session.created_at),
                    encode_timestamp(session.expires_at),
                    encode_timestamp(session.last_seen_at),
                ),
            )
        # Known from here on: the token is never shown in a log line, an audit
        # row or an SSE frame, whatever its shape.
        register_secret(token)
        return IssuedPhoneSession(session=session, token=token)

    def lookup(self, token: str, *, now: datetime | None = None) -> PhoneSession | None:
        """
        The live session for a token, or None.

        The row is fetched by the token's session id and the secret is then
        checked with a constant-time comparison — against a stand-in hash when
        the id has no row, so an unknown id is indistinguishable from a wrong
        secret. "Live" is enforced here rather than left to callers: a revoked
        or expired session is never returned, so a caller cannot forget to check.
        """
        parsed = _split_token(token)
        row = None
        if parsed is not None:
            with self._db.connection() as conn:
                row = conn.execute(_SELECT_FOR_LOOKUP, (parsed[0],)).fetchone()
        presented = hash_token(parsed[1] if parsed is not None else "")
        # Compared on every path — row found or not — so none of them can be
        # told apart by how long this takes.
        matches = secrets.compare_digest(
            presented, row["token_hash"] if row is not None else ABSENT_TOKEN_HASH
        )
        if row is None or not matches:
            return None
        session = _session(row)
        return session if session.is_live(as_utc(now) if now is not None else utcnow()) else None

    def list_for_device(self, device_id: str) -> list[PhoneSession]:
        """Every session ever issued for the device, oldest first — including
        revoked and expired ones, so a caller can show the history."""
        with self._db.connection() as conn:
            rows = conn.execute(
                _SELECT + "WHERE device_id = ? ORDER BY created_at, id",
                (normalize_device_id(device_id),),
            ).fetchall()
        return [_session(row) for row in rows]

    def revoke(self, session_id: str, *, now: datetime | None = None) -> bool:
        """Revoke a session. False if it was already revoked or never existed."""
        with self._db.transaction() as conn:
            changed = conn.execute(
                "UPDATE phone_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (_stamp(now), session_id),
            ).rowcount
        return changed == 1

    def touch(self, session_id: str, *, now: datetime | None = None) -> bool:
        """Record that a live session was just used. False if it is not live."""
        at = _stamp(now)
        with self._db.transaction() as conn:
            changed = conn.execute(
                """
                UPDATE phone_sessions SET last_seen_at = ?
                 WHERE id = ? AND revoked_at IS NULL AND expires_at > ?
                """,
                (at, session_id, at),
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
                (_stamp(now),),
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
