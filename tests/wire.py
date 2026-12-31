"""
Helpers for talking to the Backend as a Laptop Agent over its WebSocket.

After `registered` every frame from the Laptop Agent is signed with the
per-session secret the Backend issued and carries the next sequence number
(#24). A fake agent that wants to be heard has to sign too — these are its
signing state. Protocol 4 made the sequence unconditional (#57): a signed
frame with no `seq` is refused on both sides, so the one frame a test may
still want to send without one is built here by hand (see `signed`).

The signing itself is the Backend's own `hmac_auth`, so a fake agent here and
the real one in `agent-installer/jarvis_agent.py` are held to exactly the same
frames (`test_message_signing.py` runs each side's output through the other).
"""

import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor

from jarvis.security import hmac_auth


def signed(secret: str, seq, type: str, *, timestamp: int | None = None, **payload) -> dict:
    """One frame as the Laptop Agent sends it: `type` and `payload`, signed
    with `secret` and numbered `seq`. `timestamp` stamps a frame to simulate
    skew.

    An integer `seq` goes through the Backend's own `sign_message`, so this
    and the real sender cannot drift apart. Anything else — `None`, or a value
    that is not an integer — is a frame the Backend can no longer build: the
    retired seq-less frame, or a malformed one from a peer that holds the
    secret. Those are signed here with the same recipe so a test can hold a
    gate to them; a test that expects `bad_sequence` from one then fails
    loudly as `bad_signature` if the recipe ever changes.
    """
    body = {"type": type, **payload}
    if isinstance(seq, int) and not isinstance(seq, bool):
        return hmac_auth.sign_message(body, secret, seq=seq, timestamp=timestamp)
    if seq is not None:
        body["seq"] = seq
    stamp = str(int(time.time() if timestamp is None else timestamp))
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    signature = hmac.new(secret.encode(), f"{stamp}.{canonical}".encode(), hashlib.sha256).hexdigest()
    return {**body, "_hmac_timestamp": stamp, "_hmac_signature": signature}


class SigningPeer:
    """The Laptop Agent's end of a test socket: it signs with the session
    secret from the `registered` frame and numbers its frames in sequence."""

    def __init__(self, registered: dict):
        self.secret: str = registered["hmac_secret"]
        self.seq: int = 0

    def frame(self, type: str, **payload) -> dict:
        self.seq += 1
        return signed(self.secret, self.seq, type, **payload)

    def send(self, ws, type: str, **payload) -> dict:
        """Put the next signed frame on `ws`; returns it."""
        frame = self.frame(type, **payload)
        ws.send_text(json.dumps(frame))
        return frame


def next_frame(pool: ThreadPoolExecutor, ws, timeout: float = 15) -> str:
    """One frame from the server, or a failure instead of a hang."""
    return pool.submit(ws.receive_text).result(timeout=timeout)


__all__ = ["signed", "SigningPeer", "next_frame"]
