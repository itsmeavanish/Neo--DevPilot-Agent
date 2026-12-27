"""
The one way a Server-Sent-Events frame is built.
"""

from __future__ import annotations

import json
from typing import Any

from jarvis.security.redact import redact_obj


def sse_frame(data: Any) -> str:
    """One ``data:`` frame for ``data``: redacted as a structure, then
    serialised exactly once — so a frame is always the JSON of what was sent.

    No pattern ever runs over the serialised text. A tool result with quotes,
    newlines or a PEM block in it arrives with its shape intact and every
    credential replaced by ``[REDACTED]``; the phone parses it as JSON.

    Non-ASCII is escaped on purpose: a lone surrogate from tool output must not
    break the stream's UTF-8 encoding, and a JSON reader sees the same text.
    """
    return f"data: {json.dumps(redact_obj(data), default=str)}\n\n"


__all__ = ["sse_frame"]
