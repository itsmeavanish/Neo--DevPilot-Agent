"""
Helpers for talking to the Backend as a Laptop Agent over its WebSocket.

After `registered` every frame from the Laptop Agent is signed with the
per-session secret the Backend issued and carries the next sequence number
(#24). A fake agent that wants to be heard has to sign too — these are its
signing state.

The signing itself is the Backend's own `hmac_auth`, so a fake agent here and
the real one in `agent-installer/jarvis_agent.py` are held to exactly the same
frames (`test_message_signing.py` runs each side's output through the other).
"""

import json
from concurrent.futures import ThreadPoolExecutor

from jarvis.security import hmac_auth


def signed(secret: str, seq, type: str, *, timestamp: int | None = None, **payload) -> dict:
    """One frame as the Laptop Agent sends it: `type` and `payload`, signed
    with `secret` and numbered `seq`. `seq=None` is the frame the agent that
    predates sequencing sends; `timestamp` stamps a frame to simulate skew."""
    return hmac_auth.sign_message({"type": type, **payload}, secret, seq=seq, timestamp=timestamp)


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
