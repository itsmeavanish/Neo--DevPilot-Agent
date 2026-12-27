"""
Device credential repository: the SQLite backend behind
`jarvis.devices.device_credentials`.

One row per enrolled device. The device token is stored as its SHA-256 hash
only; the plaintext exists exactly once, in the reply to the laptop that
enrolled. All reads and writes go through the `Database` handle, so this class
holds no state and is safe to share between threads.
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime
from typing import Any

from jarvis.core.identifiers import normalize_device_id
from jarvis.core.logging import get_logger
from jarvis.security.redact import register_secret
from jarvis.storage.columns import (
    ABSENT_TOKEN_HASH,
    as_hostname,
    encode_timestamp,
    hash_token,
    utcnow,
)
from jarvis.storage.database import Database

logger = get_logger("jarvis.storage.credentials")

__all__ = ["DeviceAlreadyEnrolledError", "DeviceCredentialRepository"]

_COLUMNS = "device_id, hostname, first_seen, last_seen"


class DeviceAlreadyEnrolledError(ValueError):
    """`enroll` was called for a device that already has a credential. Evict it
    (`remove`) first if it really must enroll again."""


def _required_device_id(device_id: str | None) -> str:
    """The canonical Device id, or a refusal: a device with no id cannot be
    enrolled or given a session."""
    did = normalize_device_id(device_id)
    if not did:
        raise ValueError("device_id is required — a device cannot be enrolled without one")
    return did

class DeviceCredentialRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def known(self, device_id: str) -> bool:
        """Has this device enrolled before?"""
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM device_credentials WHERE device_id = ?",
                (normalize_device_id(device_id),),
            ).fetchone()
        return row is not None

    def verify(self, device_id: str, token: str) -> bool:
        """
        Check a presented device token in constant time.

        The token arrives in a registration message from the network, so
        anything that is not a non-empty string is simply not a match. A device
        that has no credential is checked against a stand-in hash of the same
        length, so an unknown device costs the same comparison as a wrong token.
        """
        if not isinstance(token, str) or not token:
            return False
        presented = hash_token(token)
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT token_hash FROM device_credentials WHERE device_id = ?",
                (normalize_device_id(device_id),),
            ).fetchone()
        stored = row["token_hash"] if row is not None else ABSENT_TOKEN_HASH
        # Compared on every path — known device or not — so the two cannot be
        # told apart by how long this takes.
        matches = secrets.compare_digest(presented, stored)
        return row is not None and matches

    def enroll(self, device_id: str, hostname: str = "unknown") -> str:
        """
        Register a device that is not enrolled yet, and return its NEW plaintext
        device token (shown once).

        Raises `DeviceAlreadyEnrolledError` if the device already has a
        credential — nothing changes and the existing token keeps working.
        """
        did = _required_device_id(device_id)
        token = secrets.token_hex(32)
        register_secret(token)  # a known value: never shown in a log, audit row or frame
        now = encode_timestamp(utcnow())
        name = as_hostname(hostname)
        with self._db.transaction() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO device_credentials (device_id, token_hash, hostname, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (did, hash_token(token), name, now, now),
                )
            except sqlite3.IntegrityError as e:
                raise DeviceAlreadyEnrolledError(
                    f"Device {did} is already enrolled. Evict it (remove) first if it "
                    "must enroll again; its current token keeps working until then."
                ) from e
        logger.info("Enrolled device credential for %s (%s)", did, name)
        return token

    def touch(
        self, device_id: str, hostname: str | None = None, *, now: datetime | None = None
    ) -> None:
        """
        Refresh last_seen for a known device (no credential change), and its
        hostname when one is given.
        """
        with self._db.transaction() as conn:
            conn.execute(
                """
                UPDATE device_credentials
                   SET last_seen = ?,
                       hostname  = COALESCE(?, hostname)
                 WHERE device_id = ?
                """,
                (
                    encode_timestamp(now or utcnow()),
                    as_hostname(hostname) if hostname else None,
                    normalize_device_id(device_id),
                ),
            )

    def remove(self, device_id: str) -> bool:
        """Forget a device's credential. False if there was none to forget."""
        did = normalize_device_id(device_id)
        with self._db.transaction() as conn:
            deleted = conn.execute(
                "DELETE FROM device_credentials WHERE device_id = ?", (did,)
            ).rowcount
        if deleted:
            logger.info("Removed device credential for %s", did)
        return deleted > 0

    def list_devices(self) -> list[dict[str, Any]]:
        """Credential metadata (no hashes) for admin display."""
        with self._db.connection() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM device_credentials ORDER BY device_id"
            ).fetchall()
        return [dict(row) for row in rows]
