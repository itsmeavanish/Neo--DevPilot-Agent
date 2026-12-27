"""
Persistent device credentials for paired agents.

Threat model: the Device id — the path segment a Laptop Agent connects with,
still called "pairing code" in older code — is short and may leak or be
guessed. Once a laptop has enrolled, the server pins the Device to a long
Device token (256-bit) that only that laptop holds. Re-registration of a
known device then requires the token; without it the connection is rejected
and audited. This turns "knowing the Device id" from permanent laptop control
into a one-time enrollment opportunity.

This module is the stable API the registration handler calls. The behavior
lives in `jarvis.storage.DeviceCredentialRepository`, on the persistent
SQLite store (`jarvis.db` under the data dir): token SHA-256 hashes only,
never plaintext. The schema is owned by the migration runner; a pre-SQLite
`device_credentials.json` is imported once, by the migration that created
the table.
"""

from jarvis.storage.credentials import DeviceCredentialRepository
from jarvis.storage.database import default_database


def _store() -> DeviceCredentialRepository:
    """The credential store for the configured data dir, resolved per call so
    a changed `JARVIS_DATA_DIR` takes effect without a reload."""
    return DeviceCredentialRepository(default_database())


def known(device_id: str) -> bool:
    """Has this device enrolled before?"""
    return _store().known(device_id)


def verify(device_id: str, token: str) -> bool:
    """Check a presented device token."""
    return _store().verify(device_id, token)


def enroll(device_id: str, hostname: str = "unknown") -> str:
    """
    Register a device that is not enrolled yet, and return its NEW plaintext
    device token (shown once).

    Raises `DeviceAlreadyEnrolledError` if the device is already `known()` —
    to re-enroll a device, evict it with `remove` first, as a deliberate act.
    """
    return _store().enroll(device_id, hostname)


def touch(device_id: str, hostname: str | None = None) -> None:
    """Refresh last_seen for a known device (no credential change)."""
    _store().touch(device_id, hostname)


def remove(device_id: str) -> bool:
    """Forget a device's credential (evict a lost/stolen laptop, or allow
    re-enrollment after the agent lost its token file)."""
    return _store().remove(device_id)


def list_devices() -> list[dict]:
    """Credential metadata (no hashes) for admin display."""
    return _store().list_devices()


__all__ = ["known", "verify", "enroll", "touch", "remove", "list_devices"]
