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

import json
import ntpath
import posixpath
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from jarvis.core.constants import (
    MAX_COMMAND_TIMEOUT,
    MAX_STDIN_CHARS,
    MIN_COMMAND_TIMEOUT,
)

#: Protocol this Backend speaks. `register` negotiates the version; only the
#: versions in SUPPORTED_PROTOCOL_VERSIONS are accepted, and the denial is
#: sent before any side effect (enrollment, socket registration) so an old
#: agent is never locked out by a handshake that failed.
#:
#: 4 — every command names its origin (#25) and every frame is signed AND
#:     sequenced, with no exception (#57): the agent channel carries an
#:     allow-listed `argv` (plus optional `cwd` / `stdin`), the manual
#:     terminal carries the user's `command` string, and a signed frame
#:     without a `seq` is refused on both sides (`bad_sequence`). A protocol-3
#:     agent would run an argv frame as an empty shell line and report
#:     success, and it may send frames with no sequence, so it is refused at
#:     register and told to update.
PROTOCOL_VERSION = 4
SUPPORTED_PROTOCOL_VERSIONS: tuple[int, ...] = (4,)

#: Where an agent refused for `unsupported_protocol` should get a newer build.
#: The repo's releases page until the installer pipeline serves one.
UPGRADE_URL = "https://github.com/itsmeavanish/Neo--DevPilot-Agent/releases"

#: Bounds on a `register` frame. Everything in it is untrusted and comes back
#: out — on the wire, in log lines, in the audit trail — so nothing oversized
#: is ever echoed; it is refused by name instead.
MAX_FRAME_CHARS = 16 * 1024
_VERSION_ECHO_MAX_CHARS = 32
_IDENTITY_LIMITS = {"hostname": 255, "platform": 64, "agent_version": 64}
_DEVICE_TOKEN_MAX_CHARS = 256
MAX_CAPABILITIES = 64
#: A capability is a message-type name: a lowercase letter, then lowercase
#: letters, digits and underscores — 64 characters at most.
_CAPABILITY_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
#: A `cwd` is a path the laptop will have to resolve; bound it like the rest.
_CWD_MAX_CHARS = 4096
# Bounds on a command's `stdin` (free text for an allow-listed program) live
# with the other command bounds, in `jarvis.core.constants`.

#: Which channel a command travels on. The Laptop Agent enforces a different
#: policy per channel, and refuses a command that does not say.
ORIGIN_AGENT = "agent"   # an agent path: allow-listed argv, no shell, approved cwd
ORIGIN_HUMAN = "human"   # the phone's manual terminal: the user's own shell line
ORIGINS: frozenset[str] = frozenset({ORIGIN_AGENT, ORIGIN_HUMAN})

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

#: The request types that run a command on the laptop. They are never sent
#: through `AgentRegistry.send_agent_request`: a command frame is built by
#: `_command_frame`, the one place the command policy runs, so no argv can
#: reach a laptop unassessed.
COMMAND_TYPES: frozenset[str] = frozenset({"execute", "execute_stream"})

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

#: The message type of a **typed error** frame, in either direction. An agent
#: sends it to refuse a request; the Backend sends it for the one refusal that
#: is not about a request — see `CLOCK_SKEW`. It asks the receiver for nothing,
#: so it is not a capability: every agent is sent it.
TYPED_ERROR = "error"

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
REJECTED_COMMAND = "rejected_command"        # the command policy said no
#: Raised by the Laptop Agent and forwarded to the phone unchanged: the path
#: or cwd is outside every approved root, or the laptop user has not granted
#: the action (`jarvis_agent.py --allow` / `--grant`).
WORKSPACE_NOT_APPROVED = "workspace_not_approved"
GRANT_REQUIRED = "grant_required"
#: Inside an approved root, and still refused: git's own directory (`.git`),
#: where what the agent writes, git runs. Only the laptop can see it.
PROTECTED_PATH = "protected_path"
#: The refusals the Laptop Agent answers before it runs anything. Each comes
#: with an `error` written for the laptop user — the exact command to run, on
#: that laptop — so a sender relays it as it came instead of rewording it.
LAPTOP_REFUSALS: frozenset[str] = frozenset({
    WORKSPACE_NOT_APPROVED, GRANT_REQUIRED, REJECTED_COMMAND, INVALID_CWD, PROTECTED_PATH,
})


def laptop_refusal(result: object) -> str | None:
    """What the laptop said when it refused to run a command, else None.

    Only the laptop knows its own paths and grants, so its refusal — the
    exact command, for that laptop — is the message a sender relays, as it
    came. Every sender asks here; none tests the set on its own.
    """
    if not isinstance(result, dict) or result.get("error_type") not in LAPTOP_REFUSALS:
        return None
    return result.get("error") or "The laptop refused this command."


#: The connection a waiter was talking to is gone: superseded by a newer
#: registration of the same device, or disconnected.
AGENT_REPLACED = "agent_replaced"
AGENT_DISCONNECTED = "agent_disconnected"
#: A frame from the laptop was genuine but its timestamp is outside the
#: window: the laptop's clock and this server's disagree by more than the
#: tolerance. Every frame from it is refused until the clock is synced, so a
#: request answered with this is a request that could never have completed —
#: it must not be left to time out.
CLOCK_SKEW = "clock_skew"


def failure(error_type: str, error: str, **extra: Any) -> dict:
    """A typed error value — the only shape the Backend fails in."""
    return {"success": False, "error_type": error_type, "error": error, **extra}


def stream_end(error_type: str, error: str) -> dict:
    """The last item of a stream that ends in a typed error: no process
    output was produced."""
    return {"type": "end", **failure(error_type, error), "exit_code": -1, "stderr": ""}


def clamp_timeout(value: object, default: int) -> int:
    """The timeout a command actually gets: an integer within
    [MIN_COMMAND_TIMEOUT, MAX_COMMAND_TIMEOUT]. What a request gets wrong —
    missing, not a number, out of range — becomes the default or the nearest
    bound, never a hang. The Laptop Agent clamps the same way before it runs."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        value = default
    return int(max(MIN_COMMAND_TIMEOUT, min(MAX_COMMAND_TIMEOUT, value)))


def cwd_error(cwd: object) -> dict | None:
    """The typed error for a `cwd` the Backend must not put on the wire, or
    None when it may be sent (including `None` itself: no cwd asked for).

    Lexical only — whether the directory exists is the laptop's call, since
    the Backend cannot see the laptop's filesystem. What is checked here is
    what only the sender can get wrong: it has to be absolute (or start with
    `~`, which the laptop expands), because a relative cwd resolves against
    wherever the agent happened to be started. The value itself is untrusted
    and never echoed back.
    """
    if cwd is None:
        return None
    if not isinstance(cwd, str) or not cwd.strip():
        return failure(INVALID_CWD, "cwd must be a non-empty path")
    if len(cwd) > _CWD_MAX_CHARS:
        return failure(INVALID_CWD, f"cwd is longer than {_CWD_MAX_CHARS} characters")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in cwd):
        return failure(INVALID_CWD, "cwd contains control characters")
    if not (cwd.startswith("~") or ntpath.isabs(cwd) or posixpath.isabs(cwd)):
        return failure(
            INVALID_CWD,
            "cwd must be an absolute path (or start with ~, which the laptop expands): "
            "a relative one resolves against wherever the agent was started",
        )
    return None


def stdin_error(stdin: object) -> dict | None:
    """The typed error for `stdin` the Backend must not put on the wire, or
    None when it may be sent (including `None` itself: nothing to feed)."""
    if stdin is None:
        return None
    if not isinstance(stdin, str) or "\x00" in stdin or len(stdin) > MAX_STDIN_CHARS:
        return failure(
            INVALID_REQUEST, f"stdin must be text of at most {MAX_STDIN_CHARS} characters, without NUL",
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


def _strip_controls(text: str) -> str:
    """Drop control and line-separator characters — these fields reach log lines."""
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Zl", "Zp"))


def _denied(reason: str, message: str, **extra: Any) -> RegistrationDenied:
    return RegistrationDenied(reason=reason, message=message, **extra)


def parse_registration_frame(text: str | None) -> RegistrationOutcome:
    """The first frame exactly as it arrived — total over anything a peer can send.

    `text` is None for a frame that is not text. Too large, not JSON, an
    integer beyond JSON's own digit limit, nesting beyond the interpreter's
    recursion limit: every unreadable frame is a typed denial, never a bare
    close.
    """
    if text is None:
        return _denied(
            INVALID_REGISTRATION,
            "First message must be a JSON text frame holding a register object.",
        )
    if len(text) > MAX_FRAME_CHARS:
        return _denied(
            INVALID_REGISTRATION,
            f"The register frame is larger than {MAX_FRAME_CHARS} characters.",
        )
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        # JSONDecodeError is a ValueError — so is an integer literal with more
        # digits than Python will parse. Deep nesting raises RecursionError.
        return _denied(
            INVALID_REGISTRATION,
            "The first message is not JSON this server can read; a register object is expected.",
        )
    return parse_registration(raw)


def _identity(raw: dict) -> tuple[dict[str, str], RegistrationDenied | None]:
    """hostname / platform / agent_version, fit to be stored and logged:
    control characters stripped, each bounded in length. An over-long or
    non-string field is refused by name; its value is never echoed."""
    fields: dict[str, str] = {}
    for name, limit in _IDENTITY_LIMITS.items():
        value = raw.get(name)
        if value is not None and not isinstance(value, str):
            return {}, _denied(INVALID_REGISTRATION, f"'{name}' must be a string.")
        text = "" if value is None else _strip_controls(value).strip()
        if len(text) > limit:
            return {}, _denied(INVALID_REGISTRATION, f"'{name}' is longer than {limit} characters.")
        fields[name] = text or "unknown"
    return fields, None


def _device_token(raw: dict) -> str | None:
    value = raw.get("device_token")
    if isinstance(value, str) and 0 < len(value.strip()) <= _DEVICE_TOKEN_MAX_CHARS:
        return value.strip()
    return None


def parse_registration(raw: object) -> RegistrationOutcome:
    """Parse an untrusted `register` message exactly once.

    Total over any JSON value: a non-object, a missing `type`, an
    out-of-range version, malformed or oversized capabilities, an agent that
    cannot be pinged — all come back as a RegistrationDenied the handler can
    send as-is. Gates run in that order, cheapest and most fundamental first.
    """
    if not isinstance(raw, dict) or raw.get("type") != "register":
        return _denied(
            INVALID_REGISTRATION,
            "First message must be a register object with type 'register'.",
        )

    offered = raw.get("protocol_version")
    # bool is an int subclass — it is still not a protocol version.
    if (
        isinstance(offered, bool)
        or not isinstance(offered, int)
        or offered not in SUPPORTED_PROTOCOL_VERSIONS
    ):
        return _denied(
            UNSUPPORTED_PROTOCOL,
            (
                f"This server speaks protocol {', '.join(map(str, SUPPORTED_PROTOCOL_VERSIONS))} "
                f"but the agent offered {_describe(offered)}. Update the agent and restart it."
            ),
            supported=SUPPORTED_PROTOCOL_VERSIONS,
            upgrade_url=UPGRADE_URL,
        )

    declared = raw.get("capabilities")
    if (
        not isinstance(declared, list)
        or len(declared) > MAX_CAPABILITIES
        or not all(isinstance(item, str) and _CAPABILITY_NAME.fullmatch(item) for item in declared)
    ):
        return _denied(
            INVALID_CAPABILITIES,
            (
                f"capabilities must be a JSON array of at most {MAX_CAPABILITIES} message-type "
                "names — lowercase letters, digits and underscores, 64 characters at most "
                "each, e.g. [\"ping\", \"execute\"]. Update the agent and restart it."
            ),
        )
    capabilities = frozenset(declared)
    missing = REQUIRED_CAPABILITIES - capabilities
    if missing:
        return _denied(
            MISSING_REQUIRED_CAPABILITIES,
            (
                "An agent that does not handle "
                f"{', '.join(sorted(missing))} cannot be registered. "
                "Update the agent and restart it."
            ),
            missing=tuple(sorted(missing)),
        )

    identity, refused = _identity(raw)
    if refused:
        return refused
    return RegistrationAccepted(
        hostname=identity["hostname"],
        platform=identity["platform"],
        agent_version=identity["agent_version"],
        device_token=_device_token(raw),
        protocol_version=offered,
        capabilities=capabilities,
    )


def _describe(value: object) -> str:
    """What to tell the agent about the version it offered. The value is
    untrusted and this text goes back on the wire, into the log and the audit
    trail — so it is repeated briefly, or not at all."""
    if value is None:
        return "no version"
    text = repr(value)
    if len(text) > _VERSION_ECHO_MAX_CHARS:
        return f"a value of type {type(value).__name__}, too long to repeat"
    return text


__all__ = [
    "PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "UPGRADE_URL",
    "MAX_FRAME_CHARS",
    "MAX_CAPABILITIES",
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
    "REJECTED_COMMAND",
    "WORKSPACE_NOT_APPROVED",
    "GRANT_REQUIRED",
    "PROTECTED_PATH",
    "LAPTOP_REFUSALS",
    "AGENT_REPLACED",
    "AGENT_DISCONNECTED",
    "ORIGIN_AGENT",
    "ORIGIN_HUMAN",
    "ORIGINS",
    "CLOCK_SKEW",
    "TYPED_ERROR",
    "failure",
    "stream_end",
    "cwd_error",
    "stdin_error",
    "clamp_timeout",
    "laptop_refusal",
    "RegistrationAccepted",
    "RegistrationDenied",
    "RegistrationOutcome",
    "parse_registration_frame",
    "parse_registration",
]
