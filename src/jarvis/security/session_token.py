"""
Short-lived opaque session tokens bound to a pairing code (HMAC).

Not JWT — compact signed payload: base64url(exp|pairing)|sig
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from jarvis.config import get_settings
from jarvis.security.redact import register_secret


class SigningSecretNotConfigured(RuntimeError):
    """The server has no Admin key configured, so there is no secret to sign with."""


def _signing_key() -> bytes:
    """HMAC key derived from the Admin key.

    Raises instead of falling back to a shipped constant: a default that is
    public knowledge would let anyone forge a session token (#18).
    """
    secret = get_settings().api_key.strip()
    if not secret:
        raise SigningSecretNotConfigured(
            "No Admin key is configured: set JARVIS_API_KEY on the server."
        )
    return hashlib.sha256((secret + ":jarvis-session").encode()).digest()


def mint_session_token(pairing_code: str, ttl_seconds: int = 3600) -> str:
    """Issue a token valid for ttl_seconds (default 1h).

    Raises SigningSecretNotConfigured when the server has no secret — tokens
    are never signed with a default key.
    """
    signing_key = _signing_key()
    code = pairing_code.strip().upper()
    exp = int(time.time()) + max(60, min(ttl_seconds, 86400))
    payload = json.dumps({"p": code, "exp": exp}, separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    sig = hmac.new(signing_key, body.encode(), hashlib.sha256).hexdigest()[:32]
    token = f"{body}.{sig}"
    register_secret(token)  # never shown in a log line, audit row or SSE frame
    return token


def verify_session_token(token: str) -> dict[str, Any] | None:
    """Return {"pairing_code": str} if valid and not expired; else None."""
    if not token or "." not in token:
        return None
    try:
        signing_key = _signing_key()
    except SigningSecretNotConfigured:
        # Nothing could have been minted without a secret, so nothing verifies.
        return None
    body, sig = token.rsplit(".", 1)
    expect = hmac.new(signing_key, body.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expect, sig):
        return None
    pad = "=" * (-len(body) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(body + pad))
    except Exception:
        return None
    if int(data.get("exp", 0)) < int(time.time()):
        return None
    code = data.get("p")
    if not code or not isinstance(code, str):
        return None
    return {"pairing_code": code.strip().upper()}


__all__ = ["SigningSecretNotConfigured", "mint_session_token", "verify_session_token"]
