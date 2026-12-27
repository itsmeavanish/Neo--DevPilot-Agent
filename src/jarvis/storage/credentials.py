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
from typing import Any

from jarvis.core.logging import get_logger
from jarvis.storage.columns import encode_timestamp, hash_token, utcnow
from jarvis.storage.database import Database

logger = get_logger("jarvis.storage.credentials")

__all__ = ["DeviceCredentialRepository"]

_COLUMNS = "device_id, hostname, first_seen, last_seen"


class DeviceCredentialRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def known(self, device_id: str) -> bool:
        """Has this device enrolled before?"""
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM device_credentials WHERE device_id = ?", (device_id.upper(),)
            ).fetchone()
        return row is not None

    def verify(self, device_id: str, token: str) -> bool:
        """
        Constant-time-ish check of a presented device token.

        The token arrives in a registration message from the network, so
        anything that is not a non-empty string is simply not a match.
        """
        if not isinstance(token, str) or not token:
            return False
        presented = hash_token(token)
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT token_hash FROM device_credentials WHERE device_id = ?",
                (device_id.upper(),),
            ).fetchone()
        # An unknown device compares against the empty string rather than
        # taking a different (timable) path.
        stored = row["token_hash"] if row else ""
        return secrets.compare_digest(presented, stored)

    def enroll(self, device_id: str, hostname: str = "unknown") -> str:
        """
        Register a device and return its NEW plaintext device token (shown once).

        `first_seen` is kept if the device was enrolled before. Note that the
        stored token hash is replaced too, so the previous token stops working:
        callers decide whether a device may (re-)enroll — `agent_ws` only calls
        this for a device that is not `known()` yet.
        """
        did = device_id.upper()
        token = secrets.token_hex(32)
        now = encode_timestamp(utcnow())
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT first_seen FROM device_credentials WHERE device_id = ?", (did,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO device_credentials (device_id, token_hash, hostname, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    token_hash = excluded.token_hash,
                    hostname   = excluded.hostname,
                    last_seen  = excluded.last_seen
                """,
                (did, hash_token(token), hostname, row["first_seen"] if row else now, now),
            )
        logger.info("Enrolled device credential for %s (%s)", did, hostname)
        return token

    def touch(self, device_id: str, hostname: str | None = None) -> None:
        """Refresh last_seen for a known device (no credential change)."""
        with self._db.transaction() as conn:
            conn.execute(
                """
                UPDATE device_credentials
                   SET last_seen = ?,
                       hostname  = COALESCE(?, hostname)
                 WHERE device_id = ?
                """,
                (encode_timestamp(utcnow()), hostname, device_id.upper()),
            )

    def remove(self, device_id: str) -> bool:
        """Forget a device's credential. False if there was none to forget."""
        with self._db.transaction() as conn:
            deleted = conn.execute(
                "DELETE FROM device_credentials WHERE device_id = ?", (device_id.upper(),)
            ).rowcount
        if deleted:
            logger.info("Removed device credential for %s", device_id.upper())
        return deleted > 0

    def list_devices(self) -> list[dict[str, Any]]:
        """Credential metadata (no hashes) for admin display."""
        with self._db.connection() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM device_credentials ORDER BY device_id"
            ).fetchall()
        return [dict(row) for row in rows]
