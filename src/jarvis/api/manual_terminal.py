"""The phone's manual terminal, at every route that serves it.

Three routes carry a line the phone's user typed — `POST /agents/{id}/execute`
(the direct route), `POST /pairing/devices/{code}/execute` and the phone's
WebSocket — and each used to guard it with a copy of the same code. The
copies drifted (one accepted a whitespace-only line). This is the one gate
they all call.

The channel itself is the laptop's to grant: the line travels as typed,
labelled origin "human", and the Laptop Agent requires its `manual_terminal`
grant and logs it. What runs here is only what a sender can get wrong: a
line that is not one, and the catastrophic typo.
"""

from __future__ import annotations

from jarvis.devices import protocol
from jarvis.security.audit import audit_log
from jarvis.security.command_policy import assess_human_command

__all__ = ["manual_terminal_check"]


def manual_terminal_check(command: object, *, blocked_as: str, device: object) -> dict | None:
    """Why the Backend will not send this line, as the typed error to answer
    with — or None when the line may go to the laptop.

    A blank or non-text line is an invalid request. A catastrophic typo
    (`rm -rf /`) is refused and written to the audit as `blocked_as`, for the
    laptop `device`.
    """
    if not isinstance(command, str) or not command.strip():
        return protocol.failure(protocol.INVALID_REQUEST, "command is required")
    decision = assess_human_command(command)
    if not decision.allowed:
        audit_log(
            blocked_as,
            pairing_code=device,
            detail={"command": command, "reason": decision.reason, "origin": protocol.ORIGIN_HUMAN},
            success=False,
        )
        return protocol.failure(protocol.REJECTED_COMMAND, decision.reason or "Command not allowed")
    return None
