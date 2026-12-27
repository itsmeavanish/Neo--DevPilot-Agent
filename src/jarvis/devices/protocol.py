"""
Backend <-> Laptop Agent wire protocol: version, vocabulary and the `register`
negotiation. The single source of truth on the Backend side.

The Laptop Agent (`agent-installer/jarvis_agent.py`) ships as one file and
cannot import this module, so it carries its own copy of the version and of
the message types it handles. `tests/test_protocol_handshake.py` keeps the two
sides in agreement by running the real agent's register message through the
real handler.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Protocol this Backend speaks. `register` negotiates the version; only the
#: versions in SUPPORTED_PROTOCOL_VERSIONS are accepted, and the denial is
#: sent before any side effect (enrollment, socket registration) so an old
#: agent is never locked out by a handshake that failed.
PROTOCOL_VERSION = 3
SUPPORTED_PROTOCOL_VERSIONS: tuple[int, ...] = (3,)

#: Where an agent refused for `unsupported_protocol` should get a newer build.
#: The repo's releases page until the installer pipeline serves one.
UPGRADE_URL = "https://github.com/itsmeavanish/Neo--DevPilot-Agent/releases"

#: Machine-readable `reason` values on a `registration_denied` frame.
UNSUPPORTED_PROTOCOL = "unsupported_protocol"
INVALID_REGISTRATION = "invalid_registration"
INVALID_CAPABILITIES = "invalid_capabilities"
MISSING_REQUIRED_CAPABILITIES = "missing_required_capabilities"
DEVICE_TOKEN_MISMATCH = "device-token-mismatch"

#: Message types the Backend may send to an agent. The subset an agent
#: declared at `register` is its **capabilities** — the Backend sends it
#: nothing else (see `AgentRegistry._refusal`). A name this Backend does not
#: know is kept but never sent: capabilities are how a newer agent opts into
#: optional message types.
REQUEST_TYPES: frozenset[str] = frozenset({
    "ping",
    "execute",
    "execute_stream",
    "directory_list",
    "project_info",
    "file_read",
    "file_write",
    "file_search",
    "telemetry_request",
})

#: The Backend cannot tell whether such an agent is alive without this one,
#: so every agent must declare it to register.
REQUIRED_CAPABILITIES: frozenset[str] = frozenset({"ping"})

#: Message types an agent sends that answer a request (they carry its
#: request_id). Anything else from an agent is logged and dropped — a frame
#: of an unknown or removed type can never resolve a pending request.
RESPONSE_TYPES: frozenset[str] = frozenset({
    "result",
    "error",
    "file_content",
    "file_result",
    "directory_listing",
    "project_info_result",
    "telemetry_result",
    "search_result",
})

#: Message types an agent sends while one `execute_stream` is running.
STREAM_TYPES: frozenset[str] = frozenset({"stream_chunk", "stream_end"})

#: `error_type` values — the machine-readable kind on a typed error. Every
#: failure the registry returns is a value with `success: False`, an
#: `error_type` and a human-readable `error`. (The Laptop Agent uses the same
#: key on its own replies, e.g. `invalid_cwd`.)
AGENT_NOT_FOUND = "agent_not_found"          # no such device is registered
AGENT_OFFLINE = "agent_offline"              # registered, but marked offline
AGENT_TIMEOUT = "agent_timeout"              # the laptop did not answer in time
INVALID_RESPONSE = "invalid_response"        # the reply was not a JSON object
SEND_FAILED = "send_failed"                  # the socket would not take the frame
UNSUPPORTED_CAPABILITY = "unsupported_capability"  # message type not declared
INVALID_REQUEST = "invalid_request"
INVALID_CWD = "invalid_cwd"
#: The connection a waiter was talking to is gone: superseded by a newer
#: registration of the same device, or disconnected.
AGENT_REPLACED = "agent_replaced"
AGENT_DISCONNECTED = "agent_disconnected"


def failure(error_type: str, error: str, **extra: Any) -> dict:
    """A typed error value — the only shape the Backend fails in."""
    return {"success": False, "error_type": error_type, "error": error, **extra}


def stream_end(error_type: str, error: str) -> dict:
    """The last item of a stream that ends in a typed error: no process
    output was produced."""
    return {"type": "end", **failure(error_type, error), "exit_code": -1, "stderr": ""}


def cwd_error(cwd: object) -> dict | None:
    """The typed error for a `cwd` the Backend must not put on the wire, or
    None when it may be sent (including `None` itself: no cwd asked for).

    Lexical only — whether the directory exists is the laptop's call, since
    the Backend cannot see the laptop's filesystem.
    """
    if cwd is None:
        return None
    if (
        not isinstance(cwd, str)
        or not cwd.strip()
        or any(ord(ch) < 32 or ch == "\x7f" for ch in cwd)
    ):
        return failure(
            INVALID_CWD,
            f"cwd must be a non-empty path without control characters, got {cwd!r}",
        )
    return None


@dataclass(frozen=True)
class RegistrationAccepted:
    """A `register` message that negotiated successfully."""

    hostname: str
    platform: str
    device_token: str | None
    protocol_version: int
    agent_version: str
    #: Message types the agent declared (its capabilities).
    capabilities: frozenset[str]


@dataclass(frozen=True)
class RegistrationDenied:
    """Why a `register` message was refused, and what the agent is told."""

    reason: str
    message: str
    # Reason-specific fields, echoed on the wire when present.
    supported: tuple[int, ...] | None = None
    upgrade_url: str | None = None
    missing: tuple[str, ...] | None = None

    def to_wire(self) -> dict[str, object]:
        """The `registration_denied` frame for the agent."""
        frame: dict[str, object] = {
            "type": "registration_denied",
            "reason": self.reason,
            "message": self.message,
        }
        if self.supported is not None:
            frame["supported"] = list(self.supported)
        if self.upgrade_url is not None:
            frame["upgrade_url"] = self.upgrade_url
        if self.missing is not None:
            frame["missing"] = list(self.missing)
        return frame


RegistrationOutcome = RegistrationAccepted | RegistrationDenied


def _text(value: object, fallback: str) -> str:
    if value is None:
        return fallback
    return str(value).strip() or fallback


def parse_registration(raw: object) -> RegistrationOutcome:
    """Parse an untrusted `register` message exactly once.

    Total over any JSON value: a non-object, a missing `type`, an
    out-of-range version, malformed capabilities or an agent that cannot be
    pinged all come back as a RegistrationDenied the handler can send as-is.
    Gates run in that order, cheapest and most fundamental first.
    """
    if not isinstance(raw, dict) or raw.get("type") != "register":
        return RegistrationDenied(
            reason=INVALID_REGISTRATION,
            message="First message must be a register object with type 'register'.",
        )

    offered = raw.get("protocol_version")
    # bool is an int subclass — it is still not a protocol version.
    if (
        isinstance(offered, bool)
        or not isinstance(offered, int)
        or offered not in SUPPORTED_PROTOCOL_VERSIONS
    ):
        return RegistrationDenied(
            reason=UNSUPPORTED_PROTOCOL,
            message=(
                f"This server speaks protocol {', '.join(map(str, SUPPORTED_PROTOCOL_VERSIONS))} "
                f"but the agent offered {_describe(offered)}. Update the agent and restart it."
            ),
            supported=SUPPORTED_PROTOCOL_VERSIONS,
            upgrade_url=UPGRADE_URL,
        )

    declared = raw.get("capabilities")
    if not isinstance(declared, list) or not all(
        isinstance(item, str) and item.strip() for item in declared
    ):
        return RegistrationDenied(
            reason=INVALID_CAPABILITIES,
            message=(
                "capabilities must be a JSON array of the message types the agent "
                "handles, e.g. [\"ping\", \"execute\"]. Update the agent and restart it."
            ),
        )
    capabilities = frozenset(item.strip() for item in declared)
    missing = REQUIRED_CAPABILITIES - capabilities
    if missing:
        return RegistrationDenied(
            reason=MISSING_REQUIRED_CAPABILITIES,
            message=(
                "An agent that does not handle "
                f"{', '.join(sorted(missing))} cannot be registered. "
                "Update the agent and restart it."
            ),
            missing=tuple(sorted(missing)),
        )

    device_token = raw.get("device_token")
    return RegistrationAccepted(
        hostname=_text(raw.get("hostname"), "unknown"),
        platform=_text(raw.get("platform"), "unknown"),
        device_token=device_token.strip() if isinstance(device_token, str) and device_token.strip() else None,
        protocol_version=offered,
        agent_version=_text(raw.get("agent_version"), "unknown"),
        capabilities=capabilities,
    )


def _describe(value: object) -> str:
    return "no version" if value is None else repr(value)


__all__ = [
    "PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "UPGRADE_URL",
    "REQUEST_TYPES",
    "REQUIRED_CAPABILITIES",
    "RESPONSE_TYPES",
    "STREAM_TYPES",
    "AGENT_NOT_FOUND",
    "AGENT_OFFLINE",
    "AGENT_TIMEOUT",
    "INVALID_RESPONSE",
    "SEND_FAILED",
    "UNSUPPORTED_PROTOCOL",
    "INVALID_REGISTRATION",
    "INVALID_CAPABILITIES",
    "MISSING_REQUIRED_CAPABILITIES",
    "DEVICE_TOKEN_MISMATCH",
    "UNSUPPORTED_CAPABILITY",
    "INVALID_REQUEST",
    "INVALID_CWD",
    "AGENT_REPLACED",
    "AGENT_DISCONNECTED",
    "failure",
    "stream_end",
    "cwd_error",
    "RegistrationAccepted",
    "RegistrationDenied",
    "RegistrationOutcome",
    "parse_registration",
]
