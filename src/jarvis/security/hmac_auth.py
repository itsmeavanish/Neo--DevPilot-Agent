"""
HMAC-SHA256 message authentication for the agent WebSocket protocol.

After `register` every frame, in both directions, is signed with the per-session
secret and carries `seq` — a sequence number that advances by one per frame in
each direction. A receiver takes a frame only when all of this holds, in this
order (see `verify_frame`):

  1. it is signed at all                        — else ``unsigned``
  2. the signature is this session's, for this
     exact frame (``seq`` included)             — else ``bad_signature``
  3. it carries a ``seq`` that is an integer
     and follows the last one accepted          — else ``bad_sequence``
  4. its timestamp is inside the window         — else ``clock_skew``

The order is the security property. Only a frame the peer really signed can be
reported as clock skew, so a forger can never draw the typed reply out of the
receiver; and a captured frame replayed later is named a replay by its
sequence, whatever its age.

Protocol 4 made the sequence unconditional (#57): a signed frame with no `seq`
is refused as ``bad_sequence``, with no setting that allows it. Both sides
always number what they send, so such a frame can only come from a peer that
predates the protocol — and `register` refuses those before a session exists.

The Laptop Agent (`agent-installer/jarvis_agent.py`) cannot import this module
and carries its own copy; `tests/test_message_signing.py` runs each side's
output through the other side.
"""

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Optional

#: How far a frame's timestamp may be from the receiver's clock. A frame older
#: or newer than this is refused as clock skew.
HMAC_TIMESTAMP_TOLERANCE_SECONDS = 30

#: Wire field names of a frame's authentication fields — not secrets, but
#: named so that no line here reads like a credential assignment to the
#: secret scanner (see tests/redaction_fixtures.py). Additive: `type` and
#: every payload key are untouched.
SIGNATURE_FIELD = "_hmac_signature"
TIMESTAMP_FIELD = "_hmac_timestamp"
SEQUENCE_FIELD = "seq"

#: Why a frame was refused — machine-readable, and counted per agent by the
#: inbound gate.
UNREADABLE = "unreadable"        # not a JSON object at all
UNSIGNED = "unsigned"            # not signed with both HMAC fields
BAD_SIGNATURE = "bad_signature"  # not signed with this session's secret
BAD_SEQUENCE = "bad_sequence"    # missing, replayed, out of order, or not an integer
CLOCK_SKEW = "clock_skew"        # genuine, but outside the timestamp window


def generate_shared_secret() -> str:
    """Generate a 32-byte hex shared secret for HMAC signing."""
    return secrets.token_hex(32)


def sign_message(
    payload: dict,
    shared_secret: str,
    *,
    seq: int,
    timestamp: Optional[int] = None,
) -> dict:
    """
    Sign a frame with HMAC-SHA256.

    Adds `seq`, `_hmac_timestamp` and `_hmac_signature`. The sequence is
    signed with the rest, so a replay cannot be renumbered. `seq` is required
    and has to be an integer: every frame this Backend sends is numbered, so
    there is no way to build the frame the gate refuses for lacking one (#57).
    A `seq` already inside `payload` is replaced — the caller's counter is the
    authority.

    `timestamp` is seconds since the epoch; it defaults to now and exists so a
    test can stamp a frame.
    """
    if isinstance(seq, bool) or not isinstance(seq, int):
        raise TypeError(f"a frame's seq must be an integer, not {type(seq).__name__}")
    frame = {**payload, SEQUENCE_FIELD: seq}
    timestamp_str = str(int(time.time() if timestamp is None else timestamp))
    signature = hmac.new(
        shared_secret.encode(),
        f"{timestamp_str}.{_canonical_json(frame)}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return {**frame, TIMESTAMP_FIELD: timestamp_str, SIGNATURE_FIELD: signature}


def verify_message(
    payload: dict, shared_secret: str, tolerance: int = HMAC_TIMESTAMP_TOLERANCE_SECONDS
) -> tuple[bool, Optional[str]]:
    """
    Verify a frame's HMAC signature and freshness.

    Returns (valid, error_reason). error_reason is None on success. The
    signature is checked before the timestamp: a forged frame is reported as
    a forgery, never as expired.
    """
    genuine, reason = _genuine(payload, shared_secret)
    if not genuine:
        return False, reason
    if abs(_clock_offset(payload)) > tolerance:
        return False, "timestamp_expired"
    return True, None


@dataclass(frozen=True)
class FrameAccepted:
    """A frame that passed the gate. `seq` is its sequence number. It is None
    only in the lenient mode (`hmac_strict` off) for an unsigned frame that
    carried none: a signed frame without one is refused."""
    message: dict
    seq: Optional[int]


@dataclass(frozen=True)
class FrameRejected:
    """A frame the gate refused. `clock_offset` is the sender's clock minus
    the receiver's, in seconds — set for `clock_skew` only. `message` is the
    frame itself when it was a JSON object: for clock skew it is genuine, so
    its `request_id` may be used to fail the request it claims to answer."""
    reason: str
    detail: str = ""
    clock_offset: Optional[float] = None
    message: Optional[dict] = None


FrameVerdict = FrameAccepted | FrameRejected


def verify_frame(
    frame: object,
    shared_secret: str,
    *,
    last_seq: int = 0,
    require_signature: bool = True,
    now: Optional[float] = None,
    tolerance: int = HMAC_TIMESTAMP_TOLERANCE_SECONDS,
) -> FrameVerdict:
    """Judge one inbound frame, total over anything a peer can send.

    `last_seq` is the last sequence number accepted on this connection, in
    this direction; the sequence starts after `registered`, so it is 0 for
    the first frame. Nothing here changes any state — a refused frame can
    never move the caller's counter.

    `require_signature=False` is the lenient mode (`hmac_strict` off): an
    unsigned frame is taken as given, the way frames were before signing. A
    frame that is signed and wrong is still refused, and so is a signed frame
    with no sequence — that rule has no lenient mode.
    """
    if not isinstance(frame, dict):
        return FrameRejected(UNREADABLE, "frame is not a JSON object")

    if not frame.get(SIGNATURE_FIELD) or not frame.get(TIMESTAMP_FIELD):
        if require_signature:
            return FrameRejected(UNSIGNED, "frame is not signed", message=frame)
        return FrameAccepted(frame, None)

    genuine, why = _genuine(frame, shared_secret)
    if not genuine:
        return FrameRejected(BAD_SIGNATURE, why, message=frame)

    # A signed frame is a sequenced one, always (#57). The missing key is
    # named apart from a bad value so the log says which it was.
    if SEQUENCE_FIELD not in frame:
        return FrameRejected(
            BAD_SEQUENCE, "a signed frame with no seq; protocol 4 requires one", message=frame
        )
    seq = frame[SEQUENCE_FIELD]
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= last_seq:
        return FrameRejected(
            BAD_SEQUENCE, f"seq {str(seq)[:40]!r} does not follow {last_seq}", message=frame
        )

    offset = _clock_offset(frame, now)
    if abs(offset) > tolerance:
        return FrameRejected(
            CLOCK_SKEW, f"timestamp is {int(round(offset))} s from this clock",
            clock_offset=offset, message=frame,
        )
    return FrameAccepted(frame, seq)


def _genuine(frame: dict, shared_secret: str) -> tuple[bool, Optional[str]]:
    """Is this frame signed with `shared_secret`, exactly as it stands?"""
    signature = frame.get(SIGNATURE_FIELD)
    timestamp_str = frame.get(TIMESTAMP_FIELD)
    if not isinstance(signature, str) or not signature or not timestamp_str:
        return False, "missing_hmac_fields"
    # The timestamp is signed as the string on the wire; it must still be a
    # number for the freshness check that follows.
    try:
        int(timestamp_str)
    except (ValueError, TypeError):
        return False, "invalid_timestamp"

    sign_input = f"{timestamp_str}.{_canonical_json(frame)}"
    expected = hmac.new(
        shared_secret.encode(), sign_input.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return False, "signature_mismatch"
    return True, None


def _clock_offset(frame: dict, now: Optional[float] = None) -> float:
    """The sender's clock minus the receiver's, in seconds: positive when the
    sender is ahead."""
    receiver_time = time.time() if now is None else now
    return int(frame[TIMESTAMP_FIELD]) - receiver_time


def _canonical_json(payload: dict) -> str:
    """Produce a deterministic JSON string for signing (excludes HMAC fields)."""
    filtered = {k: v for k, v in payload.items() if not k.startswith("_hmac_")}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"))


__all__ = [
    "HMAC_TIMESTAMP_TOLERANCE_SECONDS",
    "SIGNATURE_FIELD",
    "TIMESTAMP_FIELD",
    "SEQUENCE_FIELD",
    "UNREADABLE",
    "UNSIGNED",
    "BAD_SIGNATURE",
    "BAD_SEQUENCE",
    "CLOCK_SKEW",
    "generate_shared_secret",
    "sign_message",
    "verify_message",
    "FrameAccepted",
    "FrameRejected",
    "FrameVerdict",
    "verify_frame",
]
