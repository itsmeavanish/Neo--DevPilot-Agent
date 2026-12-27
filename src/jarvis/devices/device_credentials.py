"""
Persistent device credentials for paired agents.

Threat model: the pairing code (== device_id) is short and may leak or be
guessed. Once a laptop has enrolled, the server pins the device to a long
device token (256-bit) that only that laptop holds. Re-registration of a
known device then requires the token; without it the connection is rejected
and audited. This turns "knowing the code" from permanent laptop control
into a one-time enrollment opportunity.

Storage: a JSON file under the data dir — token SHA-256 hashes only, never
plaintext. Atomic writes. (On the Render free tier this survives restarts
but not redeploys; Phase 1 moves durable state to persistent storage.)
"""

import hashlib
import json
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

from jarvis.core.logging import get_logger
from jarvis.security.redact import redact

logger = get_logger("jarvis.devices.device_credentials")

_LOCK = threading.Lock()


def _credentials_path() -> Path:
    from jarvis.config import get_settings
    return get_settings().data_dir / "device_credentials.json"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _load() -> dict:
    path = _credentials_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(redact(f"Could not read device credentials ({path}): {e}"))
        return {}


def _save(data: dict) -> None:
    path = _credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def known(device_id: str) -> bool:
    with _LOCK:
        return device_id.upper() in _load()


def verify(device_id: str, token: str) -> bool:
    """Constant-time-ish check of a presented device token."""
    if not token:
        return False
    presented = _hash_token(token)
    stored = _load().get(device_id.upper(), {}).get("token_hash", "")
    return secrets.compare_digest(presented, stored)


def enroll(device_id: str, hostname: str = "unknown") -> str:
    """
    Register a device and return its NEW plaintext device token (shown once).

    If the device is already known the stored credential is kept and its
    hostname/last_seen refreshed — but no new token is issued; the caller
    must have verified the existing token first.
    """
    did = device_id.upper()
    token = secrets.token_hex(32)
    now = datetime.now(timezone.utc).isoformat()
    with _LOCK:
        data = _load()
        existing = data.get(did)
        data[did] = {
            "token_hash": _hash_token(token),
            "hostname": hostname,
            "first_seen": (existing or {}).get("first_seen", now),
            "last_seen": now,
        }
        _save(data)
    logger.info(redact(f"Enrolled device credential for {did} ({hostname})"))
    return token


def touch(device_id: str, hostname: str | None = None) -> None:
    """Refresh last_seen for a known device (no credential change)."""
    did = device_id.upper()
    with _LOCK:
        data = _load()
        entry = data.get(did)
        if not entry:
            return
        entry["last_seen"] = datetime.now(timezone.utc).isoformat()
        if hostname:
            entry["hostname"] = hostname
        _save(data)


def remove(device_id: str) -> bool:
    """Forget a device's credential (evict a lost/stolen laptop, or allow
    re-enrollment after the agent lost its token file)."""
    did = device_id.upper()
    with _LOCK:
        data = _load()
        if did not in data:
            return False
        del data[did]
        _save(data)
    logger.info(redact(f"Removed device credential for {did}"))
    return True


def list_devices() -> list[dict]:
    """Credential metadata (no hashes) for admin display."""
    with _LOCK:
        data = _load()
    return [
        {"device_id": did, "hostname": e.get("hostname", "unknown"),
         "first_seen": e.get("first_seen"), "last_seen": e.get("last_seen")}
        for did, e in sorted(data.items())
    ]


__all__ = ["known", "verify", "enroll", "touch", "remove", "list_devices"]
