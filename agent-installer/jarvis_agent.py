#!/usr/bin/env python3
"""
JARVIS Remote Agent - Lightweight Edition
Connect your laptop to JARVIS mobile app.
"""
import asyncio
import inspect
import ipaddress
import json
import ntpath
import os
import platform
import posixpath
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections import OrderedDict
from datetime import datetime, timezone
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit
# Auto-install dependencies
for pkg in ["websockets", "psutil"]:
    try:
        __import__(pkg)
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg, "-q"])
import websockets
import psutil

# Configuration
SERVER_URL = os.getenv("JARVIS_SERVER", "https://neo-api-oths.onrender.com")
DEVICE_NAME = os.getenv("JARVIS_DEVICE_NAME", platform.node())
# Generate or load pairing code (unique per laptop)
CONFIG_DIR = Path.home() / ".jarvis"
CONFIG_DIR.mkdir(exist_ok=True)
PAIRING_CODE_FILE = CONFIG_DIR / "pairing_code"
# Long-lived device identity token issued by the server on first enrollment.
# Knowing the pairing code alone can no longer steal this laptop's session.
DEVICE_TOKEN_FILE = CONFIG_DIR / "device_token"
API_KEY_FILE = CONFIG_DIR / "api_key"
# The laptop user's own policy (approved roots + grants) and the local audit
# trail — see "On-laptop enforcement" at the bottom of this file.
POLICY_FILE = CONFIG_DIR / "approved_roots.json"
AUDIT_FILE = CONFIG_DIR / "audit.log"


def get_api_key():
    """Server API key: JARVIS_API_KEY env var wins, else ~/.jarvis/api_key."""
    key = os.getenv("JARVIS_API_KEY", "").strip()
    if key:
        return key
    if API_KEY_FILE.exists():
        return API_KEY_FILE.read_text(encoding="utf-8").strip() or None
    return None


def get_device_token():
    if DEVICE_TOKEN_FILE.exists():
        return DEVICE_TOKEN_FILE.read_text(encoding="utf-8").strip() or None
    return None


def save_device_token(token: str):
    DEVICE_TOKEN_FILE.write_text(token, encoding="utf-8")


def get_pairing_code():
    """Generate or load the unique pairing code for this laptop."""
    if PAIRING_CODE_FILE.exists():
        return PAIRING_CODE_FILE.read_text(encoding="utf-8").strip()
    # Generate 6-character uppercase code (easy to type on phone)
    code = secrets.token_hex(3).upper()  # e.g., "A1B2C3"
    PAIRING_CODE_FILE.write_text(code, encoding="utf-8")
    return code
PAIRING_CODE = get_pairing_code()

# ── Protocol ────────────────────────────────────────────────────────────────
# `register` negotiates the protocol with the server: it refuses any version
# but its own and only sends the message types declared below. Bump the
# version with every incompatible change, together with the server's
# `jarvis.devices.protocol`.
PROTOCOL_VERSION = 4
# Shown to the phone/ops in the device list — bump with each agent release.
# 4.0: protocol 4 — approved roots and grants enforced on the laptop, the two
#      command channels (argv-only agent channel, granted manual terminal),
#      signed frames that MUST be sequenced (a frame with no `seq` is refused),
#      WSS only, Admin key in a header, request ledger.
AGENT_VERSION = "4.0.0"
# Every message type this agent CAN handle. What it declares at `register`
# is the granted subset of these (see `granted_types`): the server sends
# nothing else. Keep in step with the dispatch table in handle_message():
# tests/test_protocol_handshake.py checks both.
CAPABILITIES = [
    "ping",
    "execute",
    "execute_stream",
    "directory_list",
    "project_info",
    "file_read",
    "file_write",
    "file_search",
    "telemetry_request",
]
# Registration denials that retrying can never fix: only a different agent
# file can register. Anything else may be repaired server-side, so it is
# retried after the long cool-down.
_DENIALS_ONLY_AN_UPDATE_FIXES = {
    "unsupported_protocol",
    "invalid_registration",
    "invalid_capabilities",
    "missing_required_capabilities",
}


class Denial(Enum):
    """What the reconnect loop does after the server refuses registration —
    or after this agent refuses the transport it was pointed at."""

    COOLDOWN = "cooldown"  # may be fixed server-side; retried after the long cool-down
    UPGRADE = "upgrade"    # no retry can ever succeed; only a new agent file can register
    REFUSED = "refused"    # no retry can ever succeed; the server URL itself is refused


# What the operator is told when the reconnect loop stops for good.
_DENIAL_HAS_NO_RETRY = {
    Denial.UPGRADE: (
        "This agent version cannot register with the server. "
        "NOT retrying — update jarvis_agent.py and restart the agent."
    ),
    Denial.REFUSED: (
        "NOT retrying — point JARVIS_SERVER at an https:// address and restart the agent."
    ),
}


def build_register_message(hostname, platform_name, device_id, device_token=None) -> dict:
    """The `register` frame: protocol version, agent version and the message
    types this agent handles (its capabilities)."""
    msg = {
        "type": "register",
        "hostname": hostname,
        "platform": platform_name,
        "device_id": device_id,
        "pairing_code": device_id,
        "protocol_version": PROTOCOL_VERSION,
        "agent_version": AGENT_VERSION,
        # Only what the laptop user has granted: the server's capability gate
        # then refuses to send the rest without a round trip.
        "capabilities": sorted(granted_types()),
    }
    if device_token:
        msg["device_token"] = device_token
    return msg


def _file_extension(filename: str) -> str:
    if "." not in filename:
        return ""
    return os.path.splitext(filename)[1]


def _detect_language(path: str) -> str:
    ext = _file_extension(path).lower()
    languages = {
        ".py": "python",
        ".js": "javascript",
        ".jsx": "javascript",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".json": "json",
        ".html": "html",
        ".css": "css",
        ".md": "markdown",
        ".yml": "yaml",
        ".yaml": "yaml",
        ".sh": "shell",
        ".sql": "sql",
        ".go": "go",
        ".rs": "rust",
        ".java": "java",
        ".txt": "text",
    }
    return languages.get(ext, "text")


def _detect_project_type(p: Path) -> str:
    if (p / "package.json").exists():
        return "Node.js"
    if (p / "requirements.txt").exists() or (p / "pyproject.toml").exists():
        return "Python"
    if (p / "go.mod").exists():
        return "Go"
    if (p / "Cargo.toml").exists():
        return "Rust"
    return "Unknown"


def _hmac_sign_message(payload: dict, shared_secret: str) -> dict:
    """Sign a message with HMAC-SHA256 (inline to avoid import dependencies).

    The same frame the server's `jarvis.security.hmac_auth.sign_message`
    produces — it verifies what this builds, and this verifies what it builds."""
    import hashlib
    import hmac as _hmac
    import time as _time
    timestamp = str(int(_time.time()))
    filtered = {k: v for k, v in payload.items() if not k.startswith("_hmac_")}
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"))
    sign_input = f"{timestamp}.{canonical}"
    signature = _hmac.new(
        shared_secret.encode(), sign_input.encode(), hashlib.sha256
    ).hexdigest()
    return {**payload, "_hmac_timestamp": timestamp, "_hmac_signature": signature}


# How far a frame's timestamp may be from this laptop's clock.
_HMAC_TOLERANCE_SECONDS = 30
# The request ledger is bounded: this many request ids, each with an outcome
# no larger than this, are remembered. A duplicate of anything else is
# refused by name rather than re-run.
DEDUPE_LEDGER_SIZE = 256
DEDUPE_MAX_OUTCOME_CHARS = 64 * 1024
# Clock skew is logged in full once per interval; a skewed server frame
# arrives at least every 30 s (the heartbeat), and one line per frame would
# bury everything else.
_CLOCK_SKEW_LOG_EVERY_SECONDS = 30.0


def _hmac_signature_genuine(frame: dict, shared_secret: str) -> bool:
    """Was this exact frame signed with `shared_secret`? Everything in it is
    covered — `seq` too, so a replay cannot be renumbered."""
    import hashlib
    import hmac as _hmac
    signature = frame.get("_hmac_signature")
    timestamp = frame.get("_hmac_timestamp")
    if not isinstance(signature, str) or not signature or not timestamp:
        return False
    try:
        int(timestamp)
    except (ValueError, TypeError):
        return False
    filtered = {k: v for k, v in frame.items() if not k.startswith("_hmac_")}
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"))
    expected = _hmac.new(
        shared_secret.encode(), f"{timestamp}.{canonical}".encode(), hashlib.sha256
    ).hexdigest()
    return _hmac.compare_digest(signature, expected)


def _verify_inbound(frame, shared_secret: str, last_seq: int, now=None):
    """Judge a frame from the server: `(seq, refusal)`, exactly one of which
    is not None. `refusal` is `(reason, offset)`; `offset` — the server's
    clock minus this laptop's, in seconds — is set for clock skew only.

    The same order as the server's gate (`jarvis.security.hmac_auth.verify_frame`),
    for the same reasons. Unsigned, then bad signature, then sequence, then
    clock: only a frame the server really signed can be called clock skew, so
    a forger never draws the typed reply; and a captured frame replayed later
    is named a replay by its sequence, however old it is.

    A signed frame is a sequenced one, always (protocol 4, #57): one with no
    `seq` is refused like a replay, and unconditionally — this gate consults
    the frame, the secret and the counter, nothing else. The Backend numbers
    every frame it sends, so a frame without one can only come from a Backend
    that predates the protocol, and `register` refuses those first.
    """
    if not isinstance(frame, dict):
        return None, ("unreadable", None)
    if not shared_secret or not frame.get("_hmac_signature") or not frame.get("_hmac_timestamp"):
        return None, ("unsigned", None)
    if not _hmac_signature_genuine(frame, shared_secret):
        return None, ("bad_signature", None)
    seq = frame.get("seq")  # absent and null are the same refusal
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= last_seq:
        return None, ("bad_sequence", None)
    offset = int(frame["_hmac_timestamp"]) - (time.time() if now is None else now)
    if abs(offset) > _HMAC_TOLERANCE_SECONDS:
        return None, ("clock_skew", offset)
    return seq, None


class _RequestLedger:
    """The request ids this agent has already run, and what each answered.

    The server mints a request id per command and a repeated id used to run
    the command a second time. Now a repeated id is answered from here —
    with the first outcome, once it exists — and never run again. Bounded:
    the oldest ids are forgotten first, and an outcome too large to keep is
    dropped (its duplicate then gets a typed `duplicate` error).
    """

    def __init__(self, capacity=None, max_outcome_chars=None):
        # Read at construction, so the module constants are the single source.
        self._capacity = DEDUPE_LEDGER_SIZE if capacity is None else capacity
        self._max_outcome_chars = DEDUPE_MAX_OUTCOME_CHARS if max_outcome_chars is None else max_outcome_chars
        self._entries: "OrderedDict[str, _Run]" = OrderedDict()

    def begin(self, request_id):
        """Start `request_id`: None if it is new (the caller runs it), or the
        run that already happened or is still going."""
        if not request_id:
            return None
        run = self._entries.get(request_id)
        if run is not None:
            return run
        self._entries[request_id] = _Run()
        while len(self._entries) > self._capacity:
            self._entries.popitem(last=False)
        return None

    def observe(self, request_id, frame: dict) -> None:
        """Remember the last frame sent for a request still being handled —
        for a stream its end, for everything else its one reply."""
        if not request_id:
            return
        run = self._entries.get(request_id)
        if run is not None and not run.done.is_set():
            run.last = frame

    def finish(self, request_id) -> None:
        """The handler for `request_id` is done: freeze what it answered and
        release anything waiting on it. Unknown ids (a duplicate's own reply,
        a frame with no id) are a no-op."""
        if not request_id:
            return
        run = self._entries.get(request_id)
        if run is None or run.done.is_set():
            return
        if run.last is not None and len(json.dumps(run.last)) <= self._max_outcome_chars:
            run.outcome = run.last
        run.last = None
        run.done.set()


class _Run:
    """One request id's handling: whether it is over (`done`), the last frame
    it sent while it ran, and — once over — the outcome kept for duplicates."""

    def __init__(self):
        self.done = asyncio.Event()
        self.last = None
        self.outcome = None


# ── Transport security (#24) ────────────────────────────────────────────────
# Where this agent may connect, how it authenticates that connection, and —
# further down, in `_send` and the gate at the top of `handle_message` — that
# every frame in both directions is signed with the session secret and
# sequenced. Handlers below the gate never see a frame that failed it.


class TransportRefused(ValueError):
    """The server URL would carry the Admin key and every command in clear
    text, or names a scheme this agent does not speak."""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:  # not an address at all
        return False


def websocket_url(server_url: str, device_id: str) -> str:
    """The WebSocket URL this agent dials for `server_url`.

    TLS only: `https://` and `wss://` become `wss://`. Clear text is allowed
    for loopback alone — local development and the smoke script — so
    `http://localhost:8000` becomes `ws://localhost:8000`, while
    `http://` to any other host is refused: over `ws://` the Admin key and
    every command travel unencrypted. A URL with no scheme is assumed to be
    behind TLS.
    """
    parts = urlsplit(server_url.strip())
    scheme = parts.scheme.lower()
    if scheme in ("", "https", "wss"):
        ws_scheme = "wss"
    elif scheme in ("http", "ws"):
        if not _is_loopback((parts.hostname or "").lower()):
            raise TransportRefused(
                f"'{scheme}://' names a server that is not this machine. The Admin key "
                "and every command would travel in clear text. Use https:// "
                "(or http://localhost for local development)."
            )
        ws_scheme = "ws"
    else:
        raise TransportRefused(f"unsupported scheme '{scheme}://' — use https://.")
    base = parts.path.rstrip("/")
    return f"{ws_scheme}://{parts.netloc}{base}/api/v1/ws/agents/{quote(device_id, safe='')}"


def _connect_headers(api_key) -> dict:
    """The keyword argument carrying the Admin key to `websockets.connect`:
    the `X-API-Key` header, never the URL. websockets 14+ calls it
    `additional_headers`, earlier versions `extra_headers`; the installer
    does not pin the version, so ask the installed one. Empty without a key."""
    if not api_key:
        return {}
    try:
        takes = inspect.signature(websockets.connect).parameters
    except (TypeError, ValueError):
        takes = {}
    name = "additional_headers" if "additional_headers" in takes else "extra_headers"
    return {name: {"X-API-Key": api_key}}


def _decode_output(b: bytes) -> str:
    """Decode process output: try UTF-8 first (most tools, Python), then the
    classic Windows codepages cmd.exe emits (cp1252 ANSI / cp437 OEM), then
    give up gracefully. Prevents mojibake for non-ASCII output."""
    if not b:
        return ""
    for enc in ("utf-8", "cp1252", "cp437"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return b.decode("utf-8", errors="replace")


# ── URL sanitising for the console ──────────────────────────────────────────
# The agent's own WebSocket URL no longer carries the Admin key (#24 sends it
# as a header) — but command output and library errors echo whatever URL they
# like, so a URL is only ever printed through _redact_urls. Mirrors
# jarvis.security.redact.redact_url — this file cannot import from src/ — and
# tests/test_phase1_reliability.py runs one URL set through both: keep the
# pattern and the suffix list identical on both sides.
_URL = re.compile(r"(?<![\w+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>\\]+")
_CREDENTIAL_PARAM_SUFFIXES = (
    "key", "token", "secret", "password", "passwd",
    "signature", "credential", "authorization", "sig", "auth", "phone_id",
)


def _is_credential_param(name):
    return name.strip().lower().replace("-", "_").endswith(_CREDENTIAL_PARAM_SUFFIXES)


def _redact_url(url):
    """One URL with its credentials masked: the password in user:pass@host and
    the values of credential-bearing query parameters. Everything else stays."""
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[REDACTED]"
    netloc, query = parts.netloc, parts.query
    if "@" in netloc:
        userinfo, _, host = netloc.rpartition("@")
        user, colon, _password = userinfo.partition(":")
        netloc = (user + colon if colon else "") + "[REDACTED]@" + host
    pairs = []
    for pair in query.split("&") if query else []:
        name, equals, _value = pair.partition("=")
        pairs.append(name + equals + "[REDACTED]" if equals and _is_credential_param(name) else pair)
    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, "&".join(pairs), parts.fragment))
    return url if rebuilt == url else rebuilt


def _redact_urls(text):
    """`text` with the credentials of every URL in it masked."""
    return _URL.sub(lambda m: _redact_url(m.group(0)), str(text))


# ── What a secret looks like outside a URL ───────────────────────────────────
# A value assigned to a credential-bearing name (`GITHUB_TOKEN=…`,
# `password: …`), passed to such a flag (`--token …`), carried in an
# authorization header or as a bearer token, or a token of a shape known by
# its prefix. Anchored by those and never by length: a commit SHA or a long
# hex id must stay readable, or the audit stops saying what ran.
_SECRET_NAMES = "|".join(_CREDENTIAL_PARAM_SUFFIXES)
_SECRET_ASSIGNED = re.compile(
    r"(?i)(?P<name>[\w.-]*(?:" + _SECRET_NAMES + r"))(?P<sep>\s*[=:]\s*)(?P<value>[^\s\"'&;|]+)"
)
_SECRET_FLAG_SHAPE = r"--?[\w.-]*(?:" + _SECRET_NAMES + r")"
_SECRET_FLAG_NAME = re.compile(r"(?i)^" + _SECRET_FLAG_SHAPE + r"$")
_SECRET_FLAG = re.compile(r"(?i)(?P<flag>" + _SECRET_FLAG_SHAPE + r")[ \t]+(?P<value>[^\s\"'&;|]+)")
_AUTH_HEADER = re.compile(
    r"(?i)\b(?P<name>authorization|proxy-authorization|(?:x-)?api-key|cookie|set-cookie)"
    r"(?P<sep>\s*:\s*)(?:(?:bearer|basic)\s+)?(?P<value>\"[^\"]*\"|'[^']*'|[^\s\"']+)"
)
_BEARER = re.compile(r"(?i)\b(?P<scheme>bearer|basic)\s+(?P<value>[A-Za-z0-9._~+/=-]{8,})")
_TOKEN_SHAPE = re.compile(
    r"\b(?:"
    r"gh[pousr]_[A-Za-z0-9]{16,}"                 # GitHub
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-(?:ant-)?[A-Za-z0-9_-]{16,}"           # OpenAI, Anthropic
    r"|AKIA[0-9A-Z]{16}"                         # AWS access key id
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"             # Slack
    r"|AIza[0-9A-Za-z_-]{30,}"                   # Google
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"   # a JWT
    r")\b"
)


def _redact_text(text) -> str:
    """Everything this agent writes about a command — the console line and
    the audit row — goes through here. Over-masking is the safe side
    (`monkey=1` is masked, as it already was in a URL)."""
    text = _redact_urls(text)
    text = _AUTH_HEADER.sub(lambda m: m.group("name") + m.group("sep") + "[REDACTED]", text)
    text = _SECRET_ASSIGNED.sub(lambda m: m.group("name") + m.group("sep") + "[REDACTED]", text)
    text = _SECRET_FLAG.sub(lambda m: m.group("flag") + " [REDACTED]", text)
    text = _BEARER.sub(lambda m: m.group("scheme") + " [REDACTED]", text)
    return _TOKEN_SHAPE.sub("[REDACTED]", text)


def _redact_argv(argv) -> list:
    """An argv with every element masked, and the value after a
    credential-bearing flag masked with it (the two are separate elements)."""
    out, mask_next = [], False
    for item in argv:
        if mask_next:
            out.append("[REDACTED]")
            mask_next = False
        elif isinstance(item, str) and _SECRET_FLAG_NAME.match(item):
            out.append(item)
            mask_next = True
        else:
            out.append(_redact_text(item))
    return out


# One predicate drives the whole spawn/kill invariant, so the two halves can
# never disagree about which platform they are on.
_ON_WINDOWS = platform.system() == "Windows"
# POSIX: every command is started as a session leader — its own session and
# process group — which is why os.killpg(proc.pid, ...) below is correct: a
# session leader's pid is its process-group id.
_OWN_SESSION = {} if _ON_WINDOWS else {"start_new_session": True}


async def _kill_and_reap(proc, wait_s: float = 5) -> bool:
    """Kill a subprocess and its children — a timed-out dev server must not
    keep running orphaned on the laptop — then wait for it to exit.

    The only way a command is ever killed here: killing and reaping are one
    step, so no caller can report a kill without having waited for it.

    Returns True once the exit is confirmed. False means the kill was issued
    but the process had not exited within `wait_s` — it must not then be
    reported as dead.
    """
    try:
        if _ON_WINDOWS:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
            )
        else:
            # Signaling the group reaches the shell and every child it
            # spawned. proc.kill() alone would only reach the shell.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # already gone
            except OSError:
                proc.kill()  # no group to signal: at least the shell
    except Exception:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=wait_s)
        return True
    except asyncio.TimeoutError:
        # Exit not confirmed: release our ends of the pipes rather than keep
        # them open on a process that may still be running. Process has no
        # public method for this; its transport is asyncio's own handle.
        try:
            getattr(proc, "_transport", None).close()
        except Exception:
            pass
        return False


async def _pause(seconds: float) -> None:
    """Wait before the next connection attempt. The one thing the reconnect
    loop waits on, so a test can replace time here instead of patching
    asyncio.sleep for the whole process."""
    await asyncio.sleep(seconds)


async def _feed_stdin(proc, data: bytes) -> None:
    """Hand a program the text the server sent for its stdin, then close it.
    A program that never reads its stdin is not an error."""
    try:
        proc.stdin.write(data)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass


async def _timeout_report(proc, timeout) -> str:
    """The timeout error, worded only by what is actually known about the
    process: "killed" appears solely when its exit has been confirmed."""
    if proc is None:
        return f"Timeout after {timeout}s"
    if await _kill_and_reap(proc):
        return f"Timeout after {timeout}s (process killed)"
    return f"Timeout after {timeout}s (kill issued; exit not confirmed)"


# ── Typed errors ────────────────────────────────────────────────────────────
# Every failure frame carries `error_type` — for the server to branch on —
# next to `error`, for a human. The names match the server's own vocabulary
# (jarvis.devices.protocol) wherever both describe the same thing.
ERR_INVALID_REQUEST = "invalid_request"     # the message cannot be acted on as sent
ERR_NOT_FOUND = "not_found"                 # no such file or directory
ERR_NOT_A_DIRECTORY = "not_a_directory"     # a directory was asked for; a file answered
ERR_PERMISSION_DENIED = "permission_denied"
ERR_TOO_LARGE = "too_large"
ERR_IO_ERROR = "io_error"                   # any other filesystem failure
ERR_FAILED = "failed"                       # anything else
ERR_INVALID_CWD = "invalid_cwd"
ERR_REJECTED_COMMAND = "rejected_command"
ERR_TIMEOUT = "timeout"
ERR_SPAWN_FAILED = "spawn_failed"
ERR_UNAUTHORIZED = "unauthorized"
ERR_UNSUPPORTED_CAPABILITY = "unsupported_capability"
# The laptop's own refusals: outside every approved root, or the laptop user
# has not granted this.
ERR_WORKSPACE_NOT_APPROVED = "workspace_not_approved"
ERR_GRANT_REQUIRED = "grant_required"
# Inside an approved root, and still not the agent's to touch: a path in
# git's own directory (`.git`), where what it writes, git runs.
ERR_PROTECTED_PATH = "protected_path"
# Added with signed, sequenced frames: the server's clock and this laptop's
# disagree, and a repeated request id whose outcome was not kept.
ERR_CLOCK_SKEW = "clock_skew"
ERR_DUPLICATE = "duplicate"


def _failure(error_type: str, error: str, **extra) -> dict:
    """A typed failure of a command: no output was produced. `error_type` is
    for the server to branch on, `error` is for a human."""
    return {
        "success": False,
        "error_type": error_type,
        "error": error,
        "stdout": "",
        "stderr": "",
        "exit_code": -1,
        **extra,
    }


def _reply_failure(reply_type: str, request_id, error_type: str, error: str, **extra) -> dict:
    """A typed failure in the shape of the reply it answers: a file
    operation's result, or an `error` frame for a message that could not be
    handled at all."""
    return {
        "type": reply_type,
        "request_id": request_id,
        "success": False,
        "error_type": error_type,
        "error": error,
        **extra,
    }


class _InvalidCwd(ValueError):
    """The server named a working directory that is not one on this laptop."""


class _Refused(Exception):
    """The laptop's policy refuses a request. Carries the typed error the
    server gets (`error_type`) and the human-readable `message`."""

    def __init__(self, error_type: str, message: str):
        super().__init__(message)
        self.error_type = error_type
        self.message = message


class _ExecutableNotFound(Exception):
    """Nothing on this laptop answers to the program the agent channel asked for."""


def _working_dir(cwd, required: bool = False, protect_git: bool = False) -> "str | None":
    """The directory a command must run in, or None for the agent's own.

    Only this laptop can see its own filesystem and its own approved roots,
    so this is where a `cwd` is judged. It has to be absolute — a relative
    one would resolve against wherever the agent happened to be started, and
    the autostart task and a manual launch do not start in the same place —
    it has to sit inside an approved root (`resolve_in_approved_root`), and
    it has to name an existing directory. `~` is expanded here, not on the
    server. Anything else raises: _InvalidCwd for a cwd the server should
    never have sent, _Refused for one the laptop user has not approved.

    `required` is the agent channel: an agent-channel command always runs
    inside an approved root, so a missing cwd is refused rather than run in
    whatever directory the agent itself was started from. `protect_git` is
    the agent channel too: a program runs there against relative paths, and
    git's own directory is not a place it runs in. The manual terminal may
    omit a cwd (the phone app never sends one) and goes where its user says."""
    if cwd is None or (isinstance(cwd, str) and not cwd.strip()):
        if required:
            raise _Refused(ERR_WORKSPACE_NOT_APPROVED, _cwd_required_message())
        return None
    if not isinstance(cwd, str):
        raise _InvalidCwd("must be a path")
    resolved, failure = resolve_in_approved_root(cwd, mutating=protect_git)
    if failure:
        error_type, message = failure
        if error_type == ERR_INVALID_REQUEST:
            raise _InvalidCwd(message)
        raise _Refused(error_type, message)
    try:
        if not Path(resolved).is_dir():
            raise _InvalidCwd(f"not an existing directory: {cwd[:256]}")
    except OSError as e:
        raise _InvalidCwd(f"cannot be used as a directory ({e})") from e
    return resolved


def _spawn_error_type(error: Exception, cwd) -> str:
    """`invalid_cwd` only when the OS says the directory itself is gone or is
    not a directory — it can vanish between the check and the spawn. Anything
    else that fails at spawn (permissions, a missing shell) is not the cwd's
    doing, even when one was given."""
    if cwd is not None and isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return ERR_INVALID_CWD
    return ERR_SPAWN_FAILED


class JarvisAgent:
    # The Admin key, when one is configured. A class-level default so `log()`
    # can redact it on any instance, however it was built.
    _api_key = None

    def __init__(self):
        # The server URL is judged before anything is dialled: a clear-text
        # remote server is refused outright (see websocket_url).
        self._transport_refused = None
        try:
            self.ws_url = websocket_url(SERVER_URL, PAIRING_CODE)
        except TransportRefused as e:
            self.ws_url = None
            self._transport_refused = str(e)
        # Use pairing code as device ID - this links app to this specific laptop
        self._api_key = get_api_key()
        if self._api_key:
            self.log("Admin key loaded (JARVIS_API_KEY / ~/.jarvis/api_key); sent as the X-API-Key header")
        self.name = DEVICE_NAME
        self.running = True
        self.ws = None
        self.hmac_secret = None
        self.capabilities = []
        self.device_token = get_device_token()
        # Set by connect() when the server refuses registration (a Denial).
        self.denied = None
        # Serializes WS sends: message handlers run as concurrent tasks, and
        # interleaved partial writes would corrupt the stream — or swap the
        # sequence numbers.
        self._send_lock = asyncio.Lock()
        # In-flight handler tasks (kept referenced so they aren't GC'd).
        self._tasks: set = set()
        # Per-session state, set up by _open_session() once `registered`
        # arrives (the handshake frames are the only unsigned ones).
        self._outbound_seq = 0      # last seq sent
        self._inbound_seq = 0       # last seq accepted from the server
        self._ledger = _RequestLedger()
        self._rejected: dict = {}   # reason -> frames refused this session
        self._last_skew_log = None  # monotonic time of the last skew log line

    def _open_session(self, hmac_secret) -> None:
        """A new session starts with `registered`: its secret, and sequence
        numbers that start over — no request id or counter carries over from
        the previous connection."""
        self.hmac_secret = hmac_secret
        self._outbound_seq = 0
        self._inbound_seq = 0
        self._ledger = _RequestLedger()
        self._rejected = {}
        self._last_skew_log = None

    def log(self, msg, level="INFO"):
        # The Admin key is never printed, whatever ends up in a message — a
        # library's exception may repeat the header it rejected. Whatever is
        # left still goes through the redaction (#53's URL rule, and a
        # secret outside a URL) — the same one the audit trail goes through.
        if self._api_key:
            msg = str(msg).replace(self._api_key, "<api-key>")
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] [{level}] {_redact_text(msg)}")
    async def connect(self):
        self.denied = None
        if self._transport_refused:
            self.log(f"Refusing to connect: {self._transport_refused}", "ERROR")
            self.denied = Denial.REFUSED
            return False
        self.log(f"Connecting to JARVIS server at {self.ws_url} ...")
        try:
            # Generous timeout: the server may be cold-starting (free-tier
            # deploys can take ~60s to answer the first request).
            self.ws = await asyncio.wait_for(
                websockets.connect(
                    self.ws_url, ping_interval=30, close_timeout=10,
                    **_connect_headers(self._api_key),
                ),
                timeout=75
            )
            # Negotiate the protocol: version, agent version, capabilities.
            reg_msg = build_register_message(
                self.name, platform.system(), PAIRING_CODE, self.device_token
            )
            await self.ws.send(json.dumps(reg_msg))
            # Wait for confirmation
            response = await asyncio.wait_for(self.ws.recv(), timeout=5)
            data = json.loads(response)
            if data.get("type") == "registered":
                # The session secret is what every later frame is verified
                # by, in both directions. Without one nothing the server
                # sends could ever be checked — refuse rather than come up
                # paired and blind.
                secret = data.get("hmac_secret")
                if not isinstance(secret, str) or not secret:
                    self.log(
                        "The server issued no HMAC secret, so nothing it sends could be "
                        "verified. Not registering — update the server.", "ERROR")
                    self.denied = Denial.COOLDOWN
                    try:
                        await self.ws.close()
                    except Exception:
                        pass  # the reason above must not be masked by the close
                    return False
                self._open_session(secret)
                # The server echoes the capabilities it will hold us to.
                self.capabilities = data.get("capabilities", [])
                new_token = data.get("device_token")
                if new_token:
                    save_device_token(new_token)
                    self.device_token = new_token
                    self.log("Device token issued by server and saved to ~/.jarvis/device_token", "INFO")
                self.log(
                    f"Connected! protocol {data.get('protocol_version', PROTOCOL_VERSION)}, "
                    f"agent {AGENT_VERSION}, {len(self.capabilities)} capabilities "
                    "(signed + sequenced frames)", "SUCCESS")
                return True
            elif data.get("type") == "registration_denied":
                self._report_denial(data)
                return False
            else:
                self.log(f"Registration failed: {data}", "ERROR")
                return False
        except asyncio.TimeoutError:
            self.log(f"Connection timeout - JARVIS server may not be running at {self.ws_url}", "ERROR")
            return False
        except Exception as e:
            self.log(f"Connection failed to {self.ws_url}: {e}", "ERROR")
            return False
    async def _send(self, payload: dict):
        """Send a frame: number it, sign it, write it — under one lock, so
        frames leave in sequence order. Nothing reaches the socket unsigned;
        without a session secret this refuses rather than send in clear.

        Every reply is also shown to the request ledger, which keeps the last
        one per request id as that request's outcome.
        """
        if not self.hmac_secret:
            raise RuntimeError("no session secret: refusing to send an unsigned frame")
        async with self._send_lock:
            self._outbound_seq += 1
            frame = _hmac_sign_message({**payload, "seq": self._outbound_seq}, self.hmac_secret)
            self._ledger.observe(payload.get("request_id"), payload)
            await self.ws.send(json.dumps(frame))

    def _report_denial(self, data: dict):
        """The server refused registration. Say why in the operator's terms
        and remember whether retrying could ever change the answer."""
        reason = data.get("reason") or "unknown"
        self.denied = (
            Denial.UPGRADE if reason in _DENIALS_ONLY_AN_UPDATE_FIXES else Denial.COOLDOWN
        )
        self.log(f"REGISTRATION DENIED ({reason}): {data.get('message', '')}", "ERROR")
        if reason == "unsupported_protocol":
            self.log(
                f"This agent ({AGENT_VERSION}) speaks protocol {PROTOCOL_VERSION}; "
                f"the server speaks {data.get('supported', [])}.", "ERROR")
            self.log(f"Get a newer agent: {data.get('upgrade_url', '(no upgrade URL given)')}", "ERROR")
        elif reason == "device-token-mismatch":
            self.log(
                "The server has pinned this pairing code to another device enrollment. "
                "Restore ~/.jarvis/device_token, or ask the server admin to clear it "
                f"(DELETE /api/v1/ws/agents/{PAIRING_CODE}/credentials), or pair again "
                "with a fresh code.", "ERROR")
        else:
            self.log(
                f"The server refused this agent ({AGENT_VERSION}) as it is. "
                "Update the agent and restart it.", "ERROR")

    async def execute(self, data: dict, request_id=None):
        """`execute`: one command on the laptop, on one of two channels.

        origin "agent" — an allow-listed argv, run without a shell, inside an
                         approved root (the Backend's policy is the first
                         line; `check_agent_argv` is the second)
        origin "human" — the phone's manual terminal: a shell string, kept
                         as typed, needs the `manual_terminal` grant, and is
                         logged as origin: human
        Failures are typed: `error_type` says which kind."""
        timeout = _clamp_timeout(data.get("timeout"), DEFAULT_EXECUTE_TIMEOUT)
        try:
            spec = _authorise_command(data)
        except (_Refused, _InvalidCwd) as e:
            self._audit_refusal(data, request_id, e)
            return _command_failure(e)
        self.log(f"Running [{spec.origin}]: {spec.summary()}")
        self._audit_command(spec, request_id)
        proc = None
        try:
            proc = await self._spawn(spec)
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(spec.stdin_bytes), timeout)
            return {
                "success": proc.returncode == 0,
                "stdout": _decode_output(stdout),
                "stderr": _decode_output(stderr),
                "exit_code": proc.returncode,
            }
        except asyncio.TimeoutError:
            error = await _timeout_report(proc, timeout)
            return _failure(ERR_TIMEOUT, error)
        except _ExecutableNotFound as e:
            return _failure(ERR_SPAWN_FAILED, str(e))
        except Exception as e:
            if proc is not None and proc.returncode is None:
                await _kill_and_reap(proc)
            return _failure(_spawn_error_type(e, spec.cwd), str(e))

    async def execute_stream(self, data: dict, request_id=None):
        """Streaming variant of execute (same two channels, same policy):
        emit stream_chunk per stdout line and a final stream_end. Used for
        live output from a long-running agent-channel program."""
        timeout = _clamp_timeout(data.get("timeout"), DEFAULT_STREAM_TIMEOUT)
        try:
            spec = _authorise_command(data)
        except (_Refused, _InvalidCwd) as e:
            self._audit_refusal(data, request_id, e)
            await self._send({"type": "stream_end", "request_id": request_id,
                              **_command_failure(e)})
            return
        self.log(f"Running [{spec.origin}]: {spec.summary()}")
        self._audit_command(spec, request_id)

        async def emit(line: str) -> None:
            await self._send({
                "type": "stream_chunk",
                "request_id": request_id,
                "data": line,
            })

        result = await self._stream(spec, timeout, emit)
        await self._send({"type": "stream_end", "request_id": request_id, **result})

    async def _stream(self, spec: "_Command", timeout: float, emit) -> dict:
        """Run `spec`, handing every stdout line to `emit`; the body of the
        final stream_end (a success, or a typed failure)."""
        proc = None
        try:
            proc = await self._spawn(spec)
            stderr_task = asyncio.create_task(proc.stderr.read())
            feeder = None
            if spec.stdin_bytes is not None:
                feeder = asyncio.create_task(_feed_stdin(proc, spec.stdin_bytes))
            # Deadline caps EVERY readline, so a silent process (output
            # redirected to a file) can't stream unbounded — the timeout
            # fires even when no lines ever arrive.
            deadline = asyncio.get_event_loop().time() + timeout
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise asyncio.TimeoutError
                if not line:
                    break
                await emit(_decode_output(line).rstrip("\r\n"))
            await proc.wait()
            if feeder is not None:
                await feeder
            return {
                "success": proc.returncode == 0,
                "stderr": _decode_output(await stderr_task),
                "exit_code": proc.returncode,
            }
        except asyncio.TimeoutError:
            error = await _timeout_report(proc, timeout)
            return _failure(ERR_TIMEOUT, error)
        except _ExecutableNotFound as e:
            return _failure(ERR_SPAWN_FAILED, str(e))
        except Exception as e:
            if proc is not None and proc.returncode is None:
                await _kill_and_reap(proc)
            return _failure(_spawn_error_type(e, spec.cwd), str(e))

    async def _spawn(self, spec: "_Command"):
        """Start an authorised command: argv, no shell, on the agent channel;
        the human's own shell line on the manual terminal."""
        if spec.origin == ORIGIN_AGENT:
            # Resolved at authorisation, against PATH entries only
            # (`_resolve_program`): the .cmd shims Windows keeps for npm,
            # code, claude... are found that way too; a bare name would not.
            if spec.program is None:
                raise _ExecutableNotFound(f"Executable not found on PATH: {spec.argv[0]}")
            return await asyncio.create_subprocess_exec(
                spec.program,
                *spec.argv[1:],
                stdin=asyncio.subprocess.PIPE if spec.stdin_bytes is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=spec.cwd,
                **_OWN_SESSION,
            )
        # The user's line gets no stdin of ours: a command that reads would
        # otherwise wait on whatever the agent itself was started with.
        return await asyncio.create_subprocess_shell(
            spec.command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            shell=True,
            cwd=spec.cwd,
            **_OWN_SESSION,
        )

    def _audit_command(self, spec: "_Command", request_id) -> None:
        _audit("command", origin=spec.origin, request_id=request_id,
               **spec.audit_fields())

    def _audit_refusal(self, data: dict, request_id, refusal: Exception) -> None:
        """A refused command, with what was asked of it — masked like a
        command that ran (a refused `--token <value>` carries the value)."""
        argv = data.get("argv")
        _audit(
            "command_refused", origin=data.get("origin") if isinstance(data.get("origin"), str) else None,
            request_id=request_id,
            error_type=getattr(refusal, "error_type", ERR_INVALID_CWD),
            error=_redact_text(str(refusal))[:500],
            command=_redact_text(_bounded(data.get("command")) or "") or None,
            argv=_redact_argv(argv[:32]) if isinstance(argv, list) else None,
            cwd=_bounded(data.get("cwd")),
        )

    def _audit_refused_path(self, operation: str, request_id, raw, failure) -> None:
        """Every refusal is written: `command_refused` for a command, this for
        a file operation — which one, the typed reason, the path asked for."""
        _audit("file_refused", operation=operation, request_id=request_id,
               error_type=failure[0], path=_redact_text(_bounded(raw) or ""))

    async def _reply_directory_list(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        show_hidden = bool(data.get("show_hidden", False))
        path, failure = resolve_in_approved_root(raw)
        if failure:
            self._audit_refused_path("directory_list", request_id, raw, failure)
            await self._send(_reply_failure(
                "directory_listing", request_id, failure[0], failure[1],
                path=_bounded(raw), files=[], count=0,
            ))
            return
        path = Path(path)

        if not path.exists():
            await self._send(_reply_failure(
                "directory_listing", request_id, ERR_NOT_FOUND, f"Path not found: {raw}",
                path=_bounded(raw), files=[], count=0,
            ))
            return
        if not path.is_dir():
            await self._send(_reply_failure(
                "directory_listing", request_id, ERR_NOT_A_DIRECTORY, f"Not a directory: {path}",
                path=str(path), files=[], count=0,
            ))
            return

        files_out = []
        try:
            for entry in sorted(path.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                name = entry.name
                if name.startswith(".") and not show_hidden:
                    continue
                try:
                    is_dir = entry.is_dir()
                    size = 0 if is_dir else entry.stat().st_size
                    ext = "" if is_dir else _file_extension(name)
                    files_out.append(
                        {
                            "name": name,
                            "path": str(entry),
                            "is_dir": is_dir,
                            "size": size,
                            "extension": ext,
                        }
                    )
                except (OSError, PermissionError):
                    continue
        except PermissionError:
            await self._send(_reply_failure(
                "directory_listing", request_id, ERR_PERMISSION_DENIED, "Permission denied",
                path=str(path), files=[], count=0,
            ))
            return

        await self._send({
            "type": "directory_listing",
            "request_id": request_id,
            "success": True,
            "path": str(path),
            "files": files_out,
            "count": len(files_out),
        })

    async def _reply_file_read(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        max_lines = int(data.get("max_lines") or 500)
        max_lines = max(1, min(max_lines, 50_000))
        path, failure = resolve_in_approved_root(raw)
        if failure:
            self._audit_refused_path("file_read", request_id, raw, failure)
            await self._send(_reply_failure(
                "file_content", request_id, failure[0], failure[1],
                path=_bounded(raw), content="", lines=0, language="text", size=0,
            ))
            return
        path = Path(path)

        if not path.exists() or not path.is_file():
            await self._send(_reply_failure(
                "file_content", request_id, ERR_NOT_FOUND, f"File not found: {raw}",
                path=_bounded(raw), content="", lines=0, language="text", size=0,
            ))
            return

        try:
            size = path.stat().st_size
        except OSError as e:
            await self._send(_reply_failure("file_content", request_id, ERR_IO_ERROR, str(e), path=raw))
            return

        if size > 5 * 1024 * 1024:
            await self._send(_reply_failure(
                "file_content", request_id, ERR_TOO_LARGE, "File too large (>5MB)",
                path=str(path), content="", lines=0, language=_detect_language(str(path)), size=size,
            ))
            return

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            await self._send(_reply_failure(
                "file_content", request_id, ERR_IO_ERROR, str(e), path=str(path),
            ))
            return

        all_lines = text.splitlines(keepends=True)
        shown = all_lines[:max_lines]
        content = "".join(shown)
        if len(all_lines) > max_lines:
            content += f"\n... (truncated, showing {max_lines}/{len(all_lines)} lines)"

        await self._send({
                    "type": "file_content",
                    "request_id": request_id,
                    "success": True,
                    "path": str(path),
                    "content": content,
                    "lines": len(all_lines),
                    "language": _detect_language(str(path)),
                    "size": size,
                })

    async def _reply_file_write(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        content = data.get("content")
        create_backup = bool(data.get("create_backup", True))

        if content is None:
            await self._send(_reply_failure(
                "file_result", request_id, ERR_INVALID_REQUEST, "content is required", path=_bounded(raw),
            ))
            return

        # Writes are contained the same way as every other file operation:
        # inside an approved root, never by a block-list of system folders —
        # and never inside git's own directory, which `git` runs from.
        resolved, failure = resolve_in_approved_root(raw, mutating=True)
        if failure:
            self._audit_refused_path("file_write", request_id, raw, failure)
            await self._send(_reply_failure(
                "file_result", request_id, failure[0], failure[1], path=_bounded(raw),
            ))
            return
        path = Path(resolved)

        backup_path = None
        try:
            if create_backup and path.is_file():
                backup_path = str(path) + ".backup"
                shutil.copy2(path, backup_path)

            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(content), encoding="utf-8")
            nbytes = len(str(content).encode("utf-8"))

            await self._send({
                        "type": "file_result",
                        "request_id": request_id,
                        "success": True,
                        "path": str(path),
                        "message": "File saved successfully",
                        "backup_path": backup_path,
                        "bytes_written": nbytes,
                    })
        except PermissionError:
            await self._send(_reply_failure(
                "file_result", request_id, ERR_PERMISSION_DENIED, "Permission denied", path=str(path),
            ))
        except OSError as e:
            await self._send(_reply_failure("file_result", request_id, ERR_IO_ERROR, str(e), path=_bounded(raw)))

    async def _reply_project_info(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        resolved, failure = resolve_in_approved_root(raw)
        if failure:
            self._audit_refused_path("project_info", request_id, raw, failure)
            await self._send(_reply_failure(
                "project_info_result", request_id, failure[0], failure[1], path=_bounded(raw),
            ))
            return
        path = Path(resolved)
        if not path.exists():
            await self._send(_reply_failure(
                "project_info_result", request_id, ERR_NOT_FOUND, f"Path not found: {raw}", path=_bounded(raw),
            ))
            return
        if not path.is_dir():
            await self._send(_reply_failure(
                "project_info_result", request_id, ERR_NOT_A_DIRECTORY, f"Not a directory: {raw}", path=_bounded(raw),
            ))
            return

        p = path
        code_extensions = {
            ".py",
            ".js",
            ".jsx",
            ".ts",
            ".tsx",
            ".java",
            ".go",
            ".rs",
            ".rb",
            ".php",
            ".c",
            ".cpp",
            ".h",
        }
        code_files = 0
        # Walk the tree, but never down into the agent's own directory.
        config_dir = _normalise_path(str(CONFIG_DIR))
        try:
            for folder, subdirs, names in os.walk(p):
                if config_dir is not None:
                    subdirs[:] = [
                        name for name in subdirs
                        if not _inside_config_dir(os.path.join(folder, name), config_dir, _fold_lexical)
                    ]
                for name in names:
                    if os.path.splitext(name)[1].lower() in code_extensions:
                        code_files += 1
                        if code_files > 1000:
                            break
        except (OSError, PermissionError):
            pass

        await self._send({
                    "type": "project_info_result",
                    "request_id": request_id,
                    "success": True,
                    "path": str(p),
                    "name": p.name,
                    "project_type": _detect_project_type(p),
                    "code_files": code_files,
                    "has_git": (p / ".git").exists(),
                    "has_package_json": (p / "package.json").exists(),
                    "has_requirements": (p / "requirements.txt").exists() or (p / "pyproject.toml").exists(),
                })

    async def _reply_file_search(self, data: dict, request_id: str | None):
        """Search files for a text pattern using subprocess grep/findstr."""
        query = (data.get("query") or "").strip()
        try:
            max_results = max(1, min(int(data.get("max_results") or 50), 1000))
        except (TypeError, ValueError):
            max_results = 50
        case_sensitive = bool(data.get("case_sensitive", False))
        file_pattern = data.get("file_pattern")  # e.g. "*.py"

        if not query:
            await self._send(_reply_failure(
                "search_result", request_id, ERR_INVALID_REQUEST, "Empty search query",
                results=[], total_matches=0,
            ))
            return

        search_path = (data.get("path") or "").strip()
        resolved, failure = resolve_in_approved_root(search_path)
        if failure:
            self._audit_refused_path("file_search", request_id, search_path, failure)
            await self._send(_reply_failure(
                "search_result", request_id, failure[0], failure[1],
                results=[], total_matches=0,
            ))
            return
        path = Path(resolved)
        if not path.exists():
            await self._send(_reply_failure(
                "search_result", request_id, ERR_NOT_FOUND, f"Path not found: {search_path}",
                results=[], total_matches=0,
            ))
            return

        results = []
        try:
            cmd, unavailable = _search_argv(
                query, str(path), max_results=max_results,
                case_sensitive=case_sensitive, file_pattern=file_pattern,
            )
            if unavailable:
                self._audit_refused_path("file_search", request_id, str(path), unavailable)
                await self._send(_reply_failure(
                    "search_result", request_id, unavailable[0], unavailable[1],
                    results=[], total_matches=0,
                ))
                return

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            output = _decode_output(stdout)

            for line in output.splitlines()[:max_results]:
                # rg / grep / findstr all print `file:line:content`. The file
                # may itself hold a colon (a Windows drive letter), so the
                # line number is what marks the boundary.
                match = re.match(r"^(.*?):(\d+):(.*)$", line)
                if not match:
                    continue
                # Every hit is a path the search tool chose, not one this
                # request named: it gets the same judgement as any other.
                hit, failure = resolve_in_approved_root(match.group(1))
                if failure:
                    continue
                results.append({
                    "file": hit,
                    "line": int(match.group(2)),
                    "content": match.group(3).strip(),
                    "match_start": 0,
                    "match_end": 0,
                })

        except asyncio.TimeoutError:
            await self._send(_reply_failure(
                "search_result", request_id, ERR_TIMEOUT, "Search timed out after 30s",
                results=[], total_matches=0,
            ))
            return
        except Exception as e:
            await self._send(_reply_failure(
                "search_result", request_id, ERR_FAILED, str(e), results=[], total_matches=0,
            ))
            return

        await self._send({
            "type": "search_result",
            "request_id": request_id,
            "success": True,
            "results": results,
            "total_matches": len(results),
        })

    async def handle_message(self, msg):
        # ── Gate (#24 transport) ──────────────────────────────────────────
        # Nothing below runs for a frame that is not signed with this
        # session's secret, that replays an older sequence number or carries
        # none at all (#57), or whose clock skew makes it unverifiable; and no
        # request id runs twice. The gate runs before the first await, so
        # concurrent handler tasks still judge frames in arrival order.
        try:
            frame = json.loads(msg)
        except ValueError:
            frame = None
        seq, refusal = _verify_inbound(frame, self.hmac_secret, self._inbound_seq)
        if refusal:
            try:
                await self._refuse(frame, refusal)
            except Exception as e:
                self.log(f"Error: {e}", "ERROR")
            return
        self._inbound_seq = seq  # an accepted frame always carries a number
        data = frame
        if data.get("type") == "error":
            # The server's typed error about the connection itself (clock
            # skew, today). It asks for nothing; the operator should see it.
            self.log(f"Server error {data.get('error_type')}: {data.get('error')}", "ERROR")
            return
        request_id = data.get("request_id")
        prior = self._ledger.begin(request_id)
        try:
            if prior is not None:
                await self._answer_duplicate(data, request_id, prior)
                return
            msg_type = data.get("type")

            if msg_type == "ping":
                await self._send({"type": "pong", "request_id": request_id})
                return

            # Capabilities and grants hold on this end too: the server
            # promised to send only what this agent declared at register, and
            # what it declared is what the laptop user has granted. A type
            # that is neither — never declared, or revoked since — gets a
            # typed refusal rather than a handler.
            if not (isinstance(msg_type, str) and msg_type in granted_types()):
                self.log(f"Refusing message type this agent does not handle: {_describe(msg_type)}", "WARN")
                if request_id:
                    await self._send(_reply_failure(
                        "error", request_id, ERR_UNSUPPORTED_CAPABILITY,
                        f"Agent {AGENT_VERSION} does not handle '{_describe(msg_type)}' "
                        "(not a granted capability on this laptop)",
                    ))
                return

            if msg_type == "execute":
                result = await self.execute(data, request_id)
                result["type"] = "result"
                result["request_id"] = request_id
                await self._send(result)

            elif msg_type == "execute_stream":
                await self.execute_stream(data, request_id)

            elif msg_type == "directory_list":
                await self._reply_directory_list(data, request_id)

            elif msg_type == "project_info":
                await self._reply_project_info(data, request_id)

            elif msg_type == "file_read":
                await self._reply_file_read(data, request_id)

            elif msg_type == "file_write":
                await self._reply_file_write(data, request_id)

            elif msg_type == "file_search":
                await self._reply_file_search(data, request_id)

            elif msg_type == "telemetry_request":
                await self._reply_telemetry(request_id)

            else:
                # Granted at register but no handler below: keep the reply
                # typed rather than letting the server wait out a timeout.
                self.log(f"No handler for granted message type: {_describe(msg_type)}", "WARN")
                if request_id:
                    await self._send(_reply_failure(
                        "error", request_id, ERR_UNSUPPORTED_CAPABILITY,
                        f"Agent {AGENT_VERSION} does not handle '{_describe(msg_type)}'",
                    ))

        except Exception as e:
            self.log(f"Error: {e}", "ERROR")
        finally:
            self._ledger.finish(request_id)

    async def _refuse(self, frame, refusal) -> None:
        """A frame the gate refused. Counted and logged, never acted on.

        Clock skew is the one refusal that gets a reply: the frame is
        genuine, so the server is told why the request it carries did not
        run — it fails that request at once instead of timing out. An
        unsigned or tampered frame that asks for something is answered
        `unauthorized`, the way a wrong session token used to be; a replay —
        or a signed frame with no sequence, which protocol 4 refuses the same
        way (#57) — gets nothing, so the original request is not answered
        twice. Only a frame's type is ever logged here, never its payload.
        """
        reason, offset = refusal
        count = self._rejected.get(reason, 0) + 1
        self._rejected[reason] = count
        if not isinstance(frame, dict):
            self.log(f"Refused a frame from the server that is not a JSON object "
                     f"[{count} this session]", "WARN")
            return
        kind = frame.get("type")
        request_id = frame.get("request_id")
        if reason == "clock_skew":
            self._log_clock_skew(offset, frame, count)
            if request_id:
                seconds = int(round(offset))
                await self._send(_reply_failure(
                    "error", request_id, ERR_CLOCK_SKEW,
                    f"This laptop's clock is {abs(seconds)} s "
                    f"{'behind' if seconds > 0 else 'ahead of'} the server's; "
                    "sync the clock (Windows: w32tm /resync).",
                    clock_offset_seconds=seconds,
                ))
        elif reason == "bad_sequence" and "seq" not in frame:
            self.log(f"Refused a signed frame with no sequence number from the server ({kind}); "
                     f"protocol 4 requires one [{count} this session]", "WARN")
        elif reason == "bad_sequence":
            self.log(f"Refused a replayed or out-of-order frame from the server ({kind}) "
                     f"[{count} this session]", "WARN")
        else:
            self.log(f"Refused {reason} frame from the server ({kind}); not acting on it "
                     f"[{count} this session]", "WARN")
            if request_id:
                await self._send(_reply_failure(
                    "error", request_id, ERR_UNAUTHORIZED,
                    f"Unauthorized: the message is {reason.replace('_', ' ')}",
                ))

    def _log_clock_skew(self, offset, frame: dict, count: int) -> None:
        """Say it once, with the number; then once per interval. Until the
        clock is synced every frame from the server is refused, so this is
        the one line that explains a laptop that looks dead."""
        now = time.monotonic()
        if self._last_skew_log is not None and now - self._last_skew_log < _CLOCK_SKEW_LOG_EVERY_SECONDS:
            return
        self._last_skew_log = now
        seconds = int(round(offset))
        said = f" Server says: {frame.get('error_type')} — {frame.get('error')}" \
            if frame.get("type") == "error" else ""
        self.log(
            f"CLOCK SKEW: this laptop's clock is {abs(seconds)} s "
            f"{'behind' if seconds > 0 else 'ahead of'} the server's; its frames cannot be "
            f"verified until it is synced (Windows: w32tm /resync). "
            f"[{count} frames refused this session]{said}", "ERROR")

    async def _answer_duplicate(self, data: dict, request_id, run: "_Run") -> None:
        """A request id that has run before: answer with that outcome — once
        it exists — instead of running the command again."""
        await run.done.wait()
        outcome = run.outcome
        if outcome is None:
            reply_type = "stream_end" if data.get("type") == "execute_stream" else "error"
            outcome = _reply_failure(
                reply_type, request_id, ERR_DUPLICATE,
                f"Request {request_id} already ran once; its outcome was not kept",
            )
        self.log(f"Duplicate request {request_id} ({data.get('type')}): answering from the ledger", "WARN")
        await self._send(dict(outcome))

    async def _reply_telemetry(self, request_id):
        """Mission-control snapshot: CPU, memory, disk, top processes."""
        try:
            du = psutil.disk_usage(str(Path.home()))
            disk_p = float(du.percent)
        except Exception:
            disk_p = 0.0
        top = []
        try:
            procs = []
            for p in psutil.process_iter(attrs=["pid", "name", "cpu_percent"]):
                try:
                    procs.append(p.info)
                except (psutil.Error, TypeError):
                    continue
            procs.sort(key=lambda i: float(i.get("cpu_percent") or 0), reverse=True)
            for info in procs[:8]:
                top.append(
                    {
                        "pid": info.get("pid"),
                        "name": str(info.get("name") or "")[:48],
                        "cpu_percent": round(float(info.get("cpu_percent") or 0), 1),
                    }
                )
        except Exception:
            pass
        telemetry = {
            "cpu_percent": float(psutil.cpu_percent(interval=0.12)),
            "memory_percent": float(psutil.virtual_memory().percent),
            "disk_percent": disk_p,
            "hostname": platform.node(),
            "platform": platform.system(),
            "top_processes": top,
        }
        await self._send({
                    "type": "telemetry_result",
                    "request_id": request_id,
                    "success": True,
                    "telemetry": telemetry,
                })

    def _dispatch(self, msg):
        """Run one message handler as a task so a long command never blocks
        status/telemetry/FS requests behind it."""
        task = asyncio.create_task(self.handle_message(msg))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _wait_until_stopped(self):
        """Idle until the process is stopped. Deliberately not an exit: the
        agent's launcher restarts an exited agent every 10 seconds, which
        would turn "stop retrying" into a tight retry loop."""
        await asyncio.Event().wait()

    async def run(self):
        print("\n" + "="*50)
        print("       JARVIS Remote Agent")
        print("="*50)
        print(f"Laptop: {self.name}")
        print(f"Server: {SERVER_URL}")
        print(f"Agent: {AGENT_VERSION} (protocol {PROTOCOL_VERSION})")
        print("="*50)
        print("")
        print("  YOUR PAIRING CODE:")
        print("")
        print(f"     >>> {PAIRING_CODE} <<<")
        print("")
        print("  Enter this code in your JARVIS app")
        print("  to connect to THIS laptop only.")
        print("")
        print("="*50 + "\n")

        # Reconnect-forever with exponential backoff + jitter. The server may
        # cold-start (60s+), the laptop may resume from sleep before Wi-Fi is
        # up, DNS may lag — giving up permanently was the old, broken behavior.
        failures = 0
        while self.running:
            delay = 5.0
            try:
                if await self.connect():
                    failures = 0
                    self.log("Waiting for commands...", "INFO")
                    async for msg in self.ws:
                        self._dispatch(msg)
                    # Clean server-side close — reconnect promptly.
                    self.log("Connection closed by server. Reconnecting...", "WARN")
                else:
                    failures += 1
                    if self.denied in _DENIAL_HAS_NO_RETRY:
                        # No retry can change the answer: only a different
                        # agent file can register, or a different server URL
                        # dialled. Stop asking — see _wait_until_stopped for
                        # why that means idling, not exiting.
                        self.log(_DENIAL_HAS_NO_RETRY[self.denied], "ERROR")
                        self.running = False
                        await self._wait_until_stopped()
                        break
                    if self.denied is Denial.COOLDOWN:
                        delay = 300.0
                    elif failures <= 3:
                        delay = 5.0
                        self.log(f"Connection attempt failed ({failures})...", "WARN")
                    else:
                        delay = min(60.0, 5.0 * (1.7 ** (failures - 3))) + random.uniform(0, 2)
                        self.log(
                            f"Server unreachable ({failures} attempts) — retrying in {delay:.0f}s. "
                            f"(If it just went to sleep, this is normal; the agent will reconnect by itself.)",
                            "WARN",
                        )

            except websockets.exceptions.ConnectionClosed:
                self.log("Connection lost. Reconnecting...", "WARN")
            except KeyboardInterrupt:
                self.log("Stopping agent...", "INFO")
                self.running = False
                break
            except Exception as e:
                failures += 1
                delay = min(60.0, 5.0 * (1.7 ** max(0, failures - 3))) + random.uniform(0, 2)
                self.log(f"Unexpected error: {e} — retrying in {delay:.0f}s", "ERROR")

            if self.running and delay > 0:
                try:
                    await _pause(delay)
                except KeyboardInterrupt:
                    self.running = False


# ═════════════════════════════════════════════════════════════════════════════
# On-laptop enforcement
#
# The agent does not trust the Backend's classification of a request; it
# enforces the laptop user's own policy, kept in one small file:
#
#   ~/.jarvis/approved_roots.json
#       {"version": 1, "roots": [...], "grants": [...]}
#
# The file is edited only through this script's flags —
#
#   python jarvis_agent.py --allow <dir>   | --disallow <dir> | --list-roots
#   python jarvis_agent.py --grant <name>  | --revoke <name>
#
# which touch the file and exit (no connection is made), and it is re-read
# on every request, so a change takes effect without restarting the agent.
#
# Three rules, applied here, on the laptop:
#   1. A message type is handled only while it is granted (`granted_types`).
#   2. Every file path and every command cwd resolves inside an approved
#      root: lexically (..-collapsed, drive/UNC aware, Windows paths
#      case-insensitive — a pure judgement of the string, so the Backend can
#      make the same one and tests can run on any OS) and, because this IS
#      the laptop, on the real filesystem too (a junction or symlink that
#      leads out of a root is refused).
#   3. Agent-channel commands run as argv with no shell, after a local copy
#      of the Backend's allow-list (the Backend's check is the first line,
#      this is the second). The manual terminal keeps shell semantics but
#      needs the separate `manual_terminal` grant, and every command on
#      either channel is written to ~/.jarvis/audit.log with its origin.
# ═════════════════════════════════════════════════════════════════════════════

ORIGIN_AGENT = "agent"
ORIGIN_HUMAN = "human"

# Grants the laptop user opts into with `--grant`; every message type in
# CAPABILITIES is granted until it is revoked.
GRANT_MANUAL_TERMINAL = "manual_terminal"
GRANT_RUN_CODE = "run_code"
GRANT_CLAUDE_CODE = "claude_code"
GRANT_GITHUB_CLI = "github_cli"
OPTIONAL_GRANTS = (GRANT_MANUAL_TERMINAL, GRANT_RUN_CODE, GRANT_CLAUDE_CODE, GRANT_GITHUB_CLI)

# Command timeouts: the BOUNDS are the server's (a request can neither hang
# the laptop nor be cut off before the phone stops waiting). The defaults
# are not alike: the server's is 60 s and it sends a timeout with every
# frame; the laptop's own applies only to a frame that carries none.
MIN_COMMAND_TIMEOUT = 1
MAX_COMMAND_TIMEOUT = 600
DEFAULT_EXECUTE_TIMEOUT = 120
DEFAULT_STREAM_TIMEOUT = 300
MAX_COMMAND_CHARS = 32_000       # Windows' own limit on a command line
MAX_STDIN_CHARS = 256_000
MAX_ARGV_ELEMENTS = 128

# The Backend's command policy (security/command_policy.py), mirrored. The
# names must stay identical on both sides; tests/test_agent_enforcement.py
# fails when they drift apart.
#
# Programs an agent-channel command may run with an approved root alone:
# every one of them treats its arguments as data.
AGENT_ALLOWED_COMMANDS = frozenset("""
    git cat ls dir pwd cd echo type where which head tail wc find grep
    ping curl wget code cursor
    tree printenv test
""".split())
# Interpreter shells: a shell for the model is a bypass of the whole policy.
AGENT_DENIED_INTERPRETERS = frozenset("""
    powershell pwsh powershell_ise cmd bash sh zsh fish csh ksh wsl wmic
    schtasks at
""".split())
# Programs that execute code or commands through their arguments. `--allow`
# alone lets the model run none of them: a file the model wrote
# (file_write evil.py) becomes a command the moment one of them runs, and
# an approved root confines file operations, not code. The laptop user opts
# in once with `--grant run_code`. Two more carry a grant of their own: an
# external coding agent, and a CLI that carries the user's GitHub login.
AGENT_GRANT_GATED = {program: GRANT_RUN_CODE for program in """
    python python3 pip pip3 uv node ts-node tsx
    npm npx yarn pnpm bun
    cargo rustc go dotnet make cmake gradle mvn
    docker docker-compose podman
    jest pytest mocha vitest eslint prettier tsc esbuild vite webpack prisma drizzle
    env
""".split()} | {"claude": GRANT_CLAUDE_CODE, "gh": GRANT_GITHUB_CLI}

# Shell syntax is refused on the agent channel even though no shell runs
# there: Windows starts npm, code, claude... through .cmd shims, and cmd.exe
# parses their arguments. Same sets as the Backend's.
_METACHARS_COMMON = set("&|;<>()\n\r\x00")
_METACHARS_WINDOWS = _METACHARS_COMMON | set("%!^")
_METACHARS_POSIX = _METACHARS_COMMON | set("$`")
METACHARS = _METACHARS_WINDOWS if _ON_WINDOWS else _METACHARS_POSIX
_METACHAR_NAMES = {
    "&": "command chaining (&)", "|": "pipes (|)", ";": "command separators (;)",
    "<": "input redirection (<)", ">": "output redirection (>)",
    "(": "subshell syntax ( )", ")": "subshell syntax ( )",
    "%": "variable expansion (%)", "!": "delayed expansion (!)", "^": "escape character (^)",
    "$": "variable/command substitution ($)", "`": "command substitution (`)",
    "\n": "a newline", "\r": "a carriage return", "\x00": "a NUL",
}


# ── The policy file ─────────────────────────────────────────────────────────

_warned: set = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        print(f"[POLICY] {message}", file=sys.stderr)


def _default_policy() -> dict:
    return {"version": 1, "roots": [], "grants": sorted(CAPABILITIES)}


def _clean_policy(raw: dict) -> dict:
    """Only what this agent understands survives a read: roots that
    normalise, in this laptop's own grammar, and grants it knows. `ping` is
    always granted — the server cannot register an agent it cannot ping. A
    file with no `grants` key is treated as the default (every message type,
    no optional grant)."""
    roots: list = []
    for item in (raw.get("roots") if isinstance(raw.get("roots"), list) else []):
        if isinstance(item, str):
            norm = _normalise_path(item)
            # A root in the other grammar can never match a path this laptop
            # spells; and a POSIX-spelled root on Windows used to match a
            # leading-slash path with no realpath pass under it.
            if norm is not None and _native_grammar(norm) and not any(_same_path(norm, kept) for kept in roots):
                roots.append(norm)
    known = set(CAPABILITIES) | set(OPTIONAL_GRANTS)
    grants = set(CAPABILITIES) if "grants" not in raw else {"ping"}
    for item in (raw.get("grants") if isinstance(raw.get("grants"), list) else []):
        if isinstance(item, str) and item in known:
            grants.add(item)
    return {"version": 1, "roots": roots, "grants": sorted(grants)}


def load_policy() -> dict:
    """The laptop user's policy, read fresh every time (it is a few hundred
    bytes, and `--allow` must work without a restart). A file that is
    missing is the default; one that cannot be read or parsed is reported
    once and treated as the default too — which has no roots and no
    optional grant, so nothing is opened by a broken file."""
    try:
        text = POLICY_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _default_policy()
    except OSError as e:
        _warn_once("read", f"cannot read {POLICY_FILE} ({e}); using defaults (no approved roots)")
        return _default_policy()
    try:
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise ValueError("not an object")
    except ValueError as e:
        _warn_once("parse", f"{POLICY_FILE} is not a policy file ({e}); using defaults (no approved roots)")
        return _default_policy()
    return _clean_policy(raw)


def save_policy(policy: dict) -> None:
    """Replace the file atomically: the running agent re-reads it at any
    moment and must never see a half-written policy."""
    POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = POLICY_FILE.with_name(POLICY_FILE.name + ".tmp")
    tmp.write_text(json.dumps(_clean_policy(policy), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, POLICY_FILE)


def grants() -> frozenset:
    return frozenset(load_policy()["grants"])


def granted_types() -> frozenset:
    """The message types this agent handles right now: what it can do, minus
    what the laptop user revoked. Declared at `register` and re-checked on
    every message, so a `--revoke` holds even before the next register."""
    return frozenset(grants()) & set(CAPABILITIES) | {"ping"}


# ── Paths: lexical grammar shared with the Backend ──────────────────────────

_WIN_DRIVE_ABS = re.compile(r"^[A-Za-z]:[\\/]")   # C:\ or C:/ (but not C:rel)
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _is_windows_style(path: str) -> bool:
    """The grammar a path is written in, judged by its shape: a drive letter
    or a UNC head is Windows', a leading slash is POSIX' — except on a
    Windows laptop, where a leading slash is its own: Windows completes a
    drive-less path (`\\foo`, `/foo`, `//server/share`) with the current
    drive, so there it is a Windows path, and never a POSIX one."""
    if _WIN_DRIVE_ABS.match(path) or path.startswith("\\\\"):
        return True
    return _ON_WINDOWS and path[:1] in ("/", "\\")


def _normalise_path(path: str) -> "str | None":
    """Absolute, `..`-collapsed and canonical for its own grammar, or None
    when the string is not an absolute path or holds a component Windows
    would silently rewrite (see _normalise_windows). Pure string work: no
    filesystem is touched, so this is the same judgement anywhere."""
    if _is_windows_style(path):
        return _normalise_windows(path)
    if posixpath.isabs(path):
        return posixpath.normpath(path)
    return None


def _normalise_windows(path: str) -> "str | None":
    path = path.replace("/", "\\")
    drive, rest = ntpath.splitdrive(path)
    if not drive:
        # Rooted but drive-less (`\foo`): Windows completes it with the
        # current drive, so it is a relative path in disguise.
        return None
    parts: list = []
    for component in rest.split("\\"):
        if component in ("", "."):
            continue
        if component == "..":
            if parts:
                parts.pop()
            continue                 # `C:\..` stays on `C:\`, as on Windows
        # Windows strips trailing dots and spaces from every name, so
        # `.. ` or `...` would become `..` after this check, and `name.`
        # would name a different file than the one checked. Refuse them all.
        if component != component.rstrip(". "):
            return None
        parts.append(component)
    return drive + "\\" + "\\".join(parts) if parts else drive + "\\"


def _fold_lexical(path: str) -> str:
    """Windows paths compare case-blind; POSIX paths are case-sensitive.
    ASCII only, like the canonical fold: beyond ASCII, a letter whose
    lowercase is another (KELVIN SIGN -> k) would make two different
    directories compare equal."""
    return path.translate(_ASCII_LOWER) if _is_windows_style(path) else path


def _fold_canonical(path: str) -> str:
    """The same fold, for a name the filesystem itself reported (realpath)."""
    return path.translate(_ASCII_LOWER) if _is_windows_style(path) else path


def _inside(path: str, root: str, fold) -> bool:
    """Is `path` `root` itself or below it? Compares on a separator boundary,
    so `C:\\Work` does not contain `C:\\Work Secrets`."""
    p, r = fold(path), fold(root)
    sep = "\\" if _is_windows_style(root) else "/"
    return p == r or p.startswith(r if r.endswith(sep) else r + sep)


def _same_path(a: str, b: str) -> bool:
    return _fold_lexical(a) == _fold_lexical(b)


def _native_grammar(path: str) -> bool:
    return _is_windows_style(path) == _ON_WINDOWS


def _unprefix(path: str) -> str:
    """`\\\\?\\C:\\x` and `C:\\x` are the same file; compare them as one."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _cli_command(*args: str) -> str:
    return " ".join([f'python "{os.path.abspath(__file__)}"', *(_quote(a) for a in args)])


def _quote(text: str) -> str:
    """Quote what a shell would otherwise split: paths and anything with a
    space. A plain word (`--grant manual_terminal`) reads better bare."""
    if any(ch in text for ch in ' "\'\\'):
        return '"' + text.replace('"', '\\"') + '"'
    return text


def _not_approved_message(path: str) -> str:
    return (
        f"Not an approved root: {path}\n"
        "This laptop's agent works only inside folders its user has approved. "
        "On this laptop run:\n\n    "
        + _cli_command("--allow", path)
        + "\n\n(see every approved root with: " + _cli_command("--list-roots") + ")"
    )


def _cwd_required_message() -> str:
    roots = load_policy()["roots"]
    listed = "\n".join(f"  {root}" for root in roots) or "  (none)"
    return (
        "An agent-channel command runs inside an approved root, and this request "
        "named no working directory (cwd). Send an absolute cwd inside one.\n"
        f"Approved roots on this laptop:\n{listed}\n"
        "Add one with: " + _cli_command("--allow", "C:\\path\\to\\project")
    )


def _grant_message(grant: str, program: str | None = None) -> str:
    """Why the laptop refused, and the command that changes it. With
    `program`, the refusal names the program that met the gate."""
    what = {
        GRANT_MANUAL_TERMINAL: "the manual terminal (commands typed on the phone)",
        GRANT_RUN_CODE: "running code from the agent channel (python, node, npm, pip, docker, ...)",
        GRANT_CLAUDE_CODE: "the Claude Code CLI",
        GRANT_GITHUB_CLI: "the GitHub CLI (gh)",
    }.get(grant, grant)
    lead = (
        f"'{program}' is not granted on this laptop: {what}. "
        if program else f"Not granted on this laptop: {what}. "
    )
    note = (
        "An approved root confines file operations, not code: with this grant "
        "the model runs code as the laptop user. "
        if grant == GRANT_RUN_CODE else ""
    )
    return (
        lead
        + note
        + "The laptop user has to allow it once, on this laptop:\n\n    "
        + _cli_command("--grant", grant)
    )


def _foreign_grammar_message(path: str) -> str:
    other, mine = ("POSIX", "Windows") if _ON_WINDOWS else ("Windows", "POSIX")
    return (
        f"{path[:200]} is spelled as a {other} path, and this laptop runs {mine}: "
        "it does not name a file here. Send the path as this laptop spells it."
    )


def _config_dir_message(path: str) -> str:
    """Never the `--allow` remediation: approving more is not the way in."""
    return (
        f"{path} is in the agent's own directory ({CONFIG_DIR}: its policy, "
        "device token and audit log). No file operation and no command reaches "
        "it, whatever the approved roots say."
    )


def _inside_config_dir(path: str, config_dir: str, fold) -> bool:
    """`~/.jarvis` itself or anything below it (either form: the lexical one
    against the normalised name, the realpath one against its real name)."""
    return _inside(path, config_dir, fold)


# ── git's own directory ──────────────────────────────────────────────────────

# `.git` as a whole path component, at any depth: `repo\.git`, `sub/.git/config`,
# and the `.git` FILE a linked work tree keeps. Case-blind on every host: on
# Windows and macOS a `.GIT` is git's own, and on Linux nothing the agent has
# to write is named that.
_GIT_INTERNALS = re.compile(r"(?i)(?:^|[\\/])\.git(?:[\\/]|$)")
# A short option takes its value attached (`curl -o.git/hooks/x`), where no
# boundary marks the start of a name — and no bare repository is spelled that way.
_GIT_TAIL = re.compile(r"(?i)\.git(?:[\\/]|$)")
# Git's own test of its directory (`is_git_directory`, setup.c): a HEAD, an
# objects directory and a refs directory. True of every git directory whatever
# it is called — `git init --separate-git-dir=<dir>` makes one that is not
# `.git` — and of nothing else a project keeps.
_GIT_DIR_MARKERS = ("HEAD", "objects", "refs")
# Windows on a name it cannot hold at all (`https:` as a directory, a path too
# long): it names nothing, like a missing one.
_WIN_NAMES_NOTHING = frozenset({123, 161, 206})  # INVALID_NAME, BAD_PATHNAME, FILENAME_EXCED_RANGE


def _git_directory_message(path: str) -> str:
    """Never the `--allow` remediation: git's directory is not the agent's
    inside an approved root either."""
    return (
        f"{path[:200]} is in git's own directory, where git finds what it runs — "
        "a hook on the next commit, an alias, a filter — for the laptop user as well. "
        "The agent changes nothing there; git's own commands work with a repository."
    )


def _git_config_message(path: str) -> str:
    return (
        f"{path[:200]} is git's configuration: a remote URL in it can carry a "
        "credential, and an alias in it runs a program. The agent does not read it; "
        "git's own commands (git config --get <name>) answer what a repository is set to."
    )


def _is_git_directory(folder: str) -> bool:
    """`folder` by its contents. Only "nothing by that name" says "not git's"
    — a name the filesystem cannot hold included. Any other OSError is not
    caught: a folder the filesystem will not speak of is not thereby not
    git's, and the caller fails closed on it."""
    try:
        for name in _GIT_DIR_MARKERS:
            os.stat(os.path.join(folder, name))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        if getattr(e, "winerror", None) in _WIN_NAMES_NOTHING:
            return False
        raise
    return True


def _enclosing_git_directory(folder: str, known: dict) -> "str | None":
    """The nearest directory at or above `folder` that is a git directory by
    its contents, or None. `known` remembers the answers within one judgement."""
    while True:
        if folder not in known:
            known[folder] = _is_git_directory(folder)
        if known[folder]:
            return folder
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def _git_protection(path: str, real: str, *, mutating: bool) -> "tuple[str, str] | None":
    """Why a path inside an approved root is still not the agent's, or None.

    Two rules. By name: any path with a `.git` component is git's own — closed
    to every write, and to a read of `config`, where a remote URL can carry a
    credential. The `.git` FILE of a linked work tree carries that name, and
    its target lies under the main repository's `.git`: both fall under the
    one rule. By contents, to a write: a directory holding git's HEAD, objects
    and refs is a git directory whatever it is called, and nothing below one
    is written — a hook there fires just the same.
    """
    for spelling in (path, real):
        if _GIT_INTERNALS.search(spelling):
            if mutating:
                return ERR_PROTECTED_PATH, _git_directory_message(path)
            if os.path.basename(spelling).lower() == "config":
                return ERR_PROTECTED_PATH, _git_config_message(path)
    if mutating:
        try:
            enclosing = _enclosing_git_directory(os.path.dirname(real), {})
        except OSError as e:
            return ERR_PROTECTED_PATH, (
                f"Cannot tell whether {path[:200]} is inside a git directory on this laptop ({e}), "
                "so nothing is written there until it can."
            )
        if enclosing is not None:
            return ERR_PROTECTED_PATH, _git_directory_message(path)
    return None


def resolve_in_approved_root(raw_path, *, mutating: bool = False) -> "tuple[str | None, tuple[str, str] | None]":
    """Judge one path against the approved roots — the containment boundary
    for every file operation and every command cwd.

    Returns (normalised_path, None) when the path may be used, else
    (None, (error_type, message)) with the reason and, where a person can
    fix it, the exact command to run.

    Four rules, in order. A laptop operates only on paths in its own
    grammar: a path of the other one does not name a file here, and on
    Windows a leading-slash path is real but drive-less. The agent's own
    directory (~/.jarvis) is unreachable whatever the roots say — it holds
    the policy this function reads. Then the roots, in two passes that
    both have to agree: a lexical one (absolute, `..`-collapsed, drive/UNC
    aware, Windows case-insensitive — the same judgement the Backend makes
    from the string alone) and a realpath pass that asks the filesystem
    where the path really leads, so a junction or symlink inside a root
    that points out of it is refused as well. When the filesystem will not
    answer, nothing is allowed: the lexical judgement never stands alone.
    And inside a root, git's own directory is still not the agent's to
    change (`_git_protection`).

    `mutating` is a write — and an agent-channel command's cwd, which a
    program writes against.
    """
    raw = raw_path.strip() if isinstance(raw_path, str) else ""
    if not raw:
        return None, (ERR_INVALID_REQUEST, "path is required")
    if any(ch in raw for ch in "\x00\r\n"):
        return None, (ERR_INVALID_REQUEST, "path contains control characters")
    if raw.startswith("~"):
        try:
            raw = os.path.expanduser(raw)
        except RuntimeError:
            return None, (ERR_INVALID_REQUEST, "cannot expand ~ (no such home on this laptop)")

    normalised = _normalise_path(raw)
    if normalised is None:
        return None, (ERR_INVALID_REQUEST, (
            f"Path must be absolute (or start with ~) and must not contain a "
            f"trailing dot or space: {raw[:200]}"
        ))
    if not _native_grammar(normalised):
        return None, (ERR_INVALID_REQUEST, _foreign_grammar_message(raw))
    config_dir = _normalise_path(str(CONFIG_DIR))
    if config_dir is not None and _inside_config_dir(normalised, config_dir, _fold_lexical):
        return None, (ERR_WORKSPACE_NOT_APPROVED, _config_dir_message(normalised))

    roots = load_policy()["roots"]
    if not any(_inside(normalised, root, _fold_lexical) for root in roots):
        return None, (ERR_WORKSPACE_NOT_APPROVED, _not_approved_message(normalised))

    try:
        real = _unprefix(os.path.realpath(normalised))
        real_config_dir = _unprefix(os.path.realpath(CONFIG_DIR))
        real_roots = [(root, _unprefix(os.path.realpath(root))) for root in roots]
    except (OSError, ValueError) as e:
        # Fail closed. Where the path really leads is exactly what could not
        # be checked, and a link that cannot be resolved is not thereby tame.
        return None, (ERR_WORKSPACE_NOT_APPROVED, (
            f"Cannot tell where {normalised} really leads on this laptop ({e}), "
            "so nothing is allowed there until it can. The laptop user can check "
            "the path for a broken link or junction."
        ))
    if _inside_config_dir(real, real_config_dir, _fold_canonical):
        return None, (ERR_WORKSPACE_NOT_APPROVED, _config_dir_message(normalised))
    for root, real_root in real_roots:
        if _inside(real, real_root, _fold_canonical):
            failure = _git_protection(normalised, real, mutating=mutating)
            return (normalised, None) if failure is None else (None, failure)
    return None, (ERR_WORKSPACE_NOT_APPROVED, (
        f"{normalised} is inside an approved root by name, but resolves outside it "
        f"on this laptop — a link or junction leads out of the root (it points to {real}). "
        "Approve the real location instead:\n\n    " + _cli_command("--allow", real)
    ))


# ── Commands: the two channels ──────────────────────────────────────────────


@dataclass
class _Command:
    """A command that passed the laptop's policy, ready to run."""
    origin: str
    cwd: Optional[str]
    argv: Optional[list] = None     # agent channel: run as argv, no shell
    command: Optional[str] = None   # manual terminal: the user's own shell line
    stdin: Optional[str] = None     # agent channel: free text for the program's stdin
    # agent channel: argv[0] as PATH resolved it (None when PATH has no such
    # program) — fixed at authorisation, so what was judged is what runs
    program: Optional[str] = None

    @property
    def stdin_bytes(self) -> "bytes | None":
        return self.stdin.encode("utf-8") if self.stdin is not None else None

    def summary(self) -> str:
        """The console line: what runs, with its secrets already masked."""
        text = " ".join(_redact_argv(self.argv)) if self.argv is not None else _redact_text(self.command or "")
        return text[:80] + ("..." if len(text) > 80 else "")

    def audit_fields(self) -> dict:
        """What the audit trail records. Masked on the way in — the trail says
        what ran, never a credential it carried — and masked before it is
        cut, so a truncated secret is not half of one in the clear. stdin is
        a length, never the text."""
        if self.argv is not None:
            return {"argv": _redact_argv(self.argv[:32]), "stdin_chars": len(self.stdin or "")}
        return {"command": _redact_text(self.command or "")[:2000]}


def _authorise_command(data: dict) -> _Command:
    """Parse one `execute` / `execute_stream` frame into a command this
    laptop will run, or raise _Refused / _InvalidCwd with the typed error.

    The channel is whatever the frame says it is — and it has to say:
    `origin: agent` carries `argv`, `origin: human` carries `command`. A
    frame that carries both, or neither, is refused: one command, one
    channel, never a guess.
    """
    origin = data.get("origin")
    has_argv = "argv" in data
    has_command = "command" in data
    if has_argv and has_command:
        raise _Refused(ERR_INVALID_REQUEST, "a command carries either argv (agent) or command (human), not both")
    current = grants()
    if origin == ORIGIN_AGENT:
        if not has_argv:
            raise _Refused(ERR_INVALID_REQUEST, (
                "an agent-channel command carries argv (a JSON array of arguments); "
                "a shell string is not accepted on this channel"
            ))
        command = _Command(
            origin=ORIGIN_AGENT,
            cwd=_working_dir(data.get("cwd"), required=True, protect_git=True),
            argv=_check_agent_argv(data.get("argv"), current),
            stdin=_check_stdin(data.get("stdin")),
        )
        # Git's directory is closed to the agent's file operations, and a
        # program is the other way to write one: judged here, with the cwd
        # the command runs in.
        reason = _git_path_refusal(command.argv, command.cwd)
        if reason:
            raise _Refused(ERR_PROTECTED_PATH, reason)
        # Resolved here, not at spawn time: a refusal because of what the
        # program turned out to be belongs before anything is logged as run.
        command.program = _resolve_program(command.argv[0])
        _check_shim_arguments(command.program, command.argv)
        return command
    if origin == ORIGIN_HUMAN:
        if has_argv:
            raise _Refused(ERR_INVALID_REQUEST, "the manual terminal sends a command string, not argv")
        return _Command(
            origin=ORIGIN_HUMAN,
            cwd=_working_dir(data.get("cwd")),
            command=_check_human_command(data.get("command"), current),
        )
    raise _Refused(ERR_INVALID_REQUEST, (
        "every command names its origin: 'agent' (argv, allow-listed, no shell) "
        "or 'human' (the manual terminal). This one did not."
    ))


def _base_command(name: str) -> str:
    """`git.EXE` -> `git`: the extension goes, so the interpreter list and the
    allow-list are keyed on the program. A path gets here only for the
    interpreter check; the allow-list never sees one (_check_agent_argv
    refuses it first)."""
    base = re.split(r"[\\/]", name)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext):
            return base[: -len(ext)]
    return base


def _check_agent_argv(argv, current: frozenset) -> list:
    """The Backend's command policy, re-applied here as the second line."""
    if not isinstance(argv, list) or not argv:
        raise _Refused(ERR_INVALID_REQUEST, "argv must be a non-empty JSON array of strings")
    if len(argv) > MAX_ARGV_ELEMENTS:
        raise _Refused(ERR_INVALID_REQUEST, f"argv has more than {MAX_ARGV_ELEMENTS} elements")
    total = 0
    for item in argv:
        if not isinstance(item, str) or not item.strip():
            raise _Refused(ERR_INVALID_REQUEST, "every argv element must be a non-empty string")
        total += len(item)
    if total > MAX_COMMAND_CHARS:
        raise _Refused(ERR_INVALID_REQUEST, f"the command is longer than {MAX_COMMAND_CHARS} characters")
    for item in argv:
        hit = sorted(set(item) & METACHARS)
        if hit:
            raise _Refused(ERR_REJECTED_COMMAND, (
                f"Rejected: shell syntax is not allowed in agent-channel commands: "
                f"{', '.join(_METACHAR_NAMES.get(ch, f'control character (U+{ord(ch):04X})') for ch in hit)}"
            ))
    base = _base_command(argv[0])
    if base in AGENT_DENIED_INTERPRETERS:
        raise _Refused(ERR_REJECTED_COMMAND, (
            f"Rejected: '{base}' runs an interpreter shell and is not allowed on the agent channel"
        ))
    if any(ch in argv[0] for ch in "/\\:"):
        # The allow-list matches a bare program name. A path names a file —
        # and a file inside an approved root is one the model wrote itself.
        # Cut to its basename, `<root>\tools\npm.cmd` passed as `npm`.
        raise _Refused(ERR_REJECTED_COMMAND, (
            f"Rejected: the allow-list matches a bare program name, and '{argv[0][:80]}' is a path. "
            f"Name the program ('{base}') and PATH finds it"
        ))
    if base in AGENT_GRANT_GATED and AGENT_GRANT_GATED[base] not in current:
        raise _Refused(ERR_GRANT_REQUIRED, _grant_message(AGENT_GRANT_GATED[base], program=base))
    if base not in AGENT_ALLOWED_COMMANDS and base not in AGENT_GRANT_GATED:
        raise _Refused(ERR_REJECTED_COMMAND, (
            f"Rejected: '{base}' is not in the agent command allow-list. "
            "Programs that run code (python, node, npm, ...) are a grant of their own: --grant run_code"
        ))
    if base == "git":
        reason = _git_refusal(argv)
        if reason:
            raise _Refused(ERR_REJECTED_COMMAND, "Rejected: " + reason)
    else:
        named = next((hit for hit in (_option_named(item, PROGRAM_REFUSED_OPTIONS.get(base, ())) for item in argv[1:]) if hit), None)
        if named:
            raise _Refused(ERR_REJECTED_COMMAND, (
                f"Rejected: '{base} {named}' {PROGRAM_REFUSED_BECAUSE[base]}. An approved root runs no code."
            ))
    return list(argv)


# ── git ──────────────────────────────────────────────────────────────────────
# The Backend's tables (security/command_policy.py), mirrored text for text
# apart from the function's name: tests/test_agent_enforcement.py runs one
# table through both. git can be pointed at a program of the caller's choosing
# through its own arguments — and at a file the model wrote: `git config
# include.path <file>` has git read one as its configuration, `--template=<dir>`
# copies hooks from one. Judged in the order git reads arguments.
#: Global options, before the subcommand only: after one, `-C` and `-c` mean
#: something else (`git log -C` finds copies, `git commit -c` reuses a message).
GIT_REFUSED_OPTIONS: tuple[str, ...] = (
    "-c", "--config-env",               # configuration on the command line
    "-C", "--git-dir", "--work-tree",   # another directory, another repository
    "--exec-path",
)
#: Wherever they appear: a program git runs, a template it copies hooks from,
#: a git directory of the caller's choosing, or a patch allowed to write
#: outside the work tree — into another repository's hooks, through stdin.
GIT_REFUSED_ANYWHERE: tuple[str, ...] = (
    "--upload-pack", "--receive-pack", "--exec",
    "--template", "--separate-git-dir",
    "--unsafe-paths",
)
#: After one subcommand only, where each has its meaning: `clone -c` sets
#: configuration in the new repository, and `-u` names the program git runs
#: on the far side (`push -u` only sets the upstream).
GIT_REFUSED_AFTER: dict[str, tuple[str, ...]] = {
    "clone": ("-c", "--config", "-u"),
    "ls-remote": ("-u",),
}
GIT_REFUSED_SUBCOMMANDS: frozenset[str] = frozenset({
    "difftool", "mergetool", "filter-branch",
})
#: A subcommand that starts with one of these hands out a credential the
#: laptop user stored: `git credential fill` prints one, and so does
#: `git credential-manager get`.
GIT_REFUSED_SUBCOMMAND_PREFIXES: tuple[str, ...] = ("credential",)
#: `git config` reads and does not write on the agent channel. Every option
#: it takes is one of these — a read, a scope — and one key may follow it
#: (two with `--get*`; the second is a value pattern). `--type=` and
#: `--default=` read only with the value attached. A list of "the keys that
#: run a program" was a block-list: `include.path`, `filter.*.process` and
#: `diff.*.textconv` were not on it, and an option's value (`-f <file>
#: alias.x cmd`) hid the key from it. What git is set to run is the laptop
#: user's to set.
GIT_CONFIG_READ_OPTIONS: frozenset[str] = frozenset({
    "--get", "--get-all", "--get-regexp",
    "--global", "--system", "--local", "--worktree",
    "--list", "-l", "--name-only", "--show-origin", "--show-scope",
    "--bool", "--int", "--bool-or-int", "--path", "--expiry-date", "--no-type",
    "--fixed-value", "--null", "-z", "--includes", "--no-includes",
})
_GIT_CONFIG_WITH_PATTERN = ("--get", "--get-all", "--get-regexp")
_GIT_CONFIG_ATTACHED = ("--type=", "--default=")
_GIT_CONFIG_WRITES = (
    "'git config' only reads on the agent channel (git config --get <name>, "
    "git config --list). What git is set to run — an alias, a hook path, a "
    "filter, an included file — is the laptop user's to set."
)
#: A subcommand with an option or a word that runs a command of the caller's
#: — or one from a file the model can write: `git submodule update` runs what
#: `.gitmodules` says.
GIT_REFUSED_PAIRS: frozenset[tuple[str, str]] = frozenset({
    ("bisect", "run"), ("rebase", "--exec"), ("rebase", "-x"),
    ("submodule", "update"), ("submodule", "foreach"),
    ("grep", "--open-files-in-pager"), ("grep", "-O"),
})
#: An `ext::` URL is a command: git runs what follows it.
GIT_REFUSED_VALUE_PREFIXES: tuple[str, ...] = ("ext::",)


def _option_named(argument: str, options) -> "str | None":
    """Which of `options` this argument is, or None. Exactly, with a value
    after `=` or attached to a short one (`-Kfile`, `-xwhoami`), or as the
    unambiguous start of a long one (`--exe`): git and the GNU tools take
    those, and which starts they take is their own business."""
    name = argument.partition("=")[0]
    for option in options:
        if name == option:
            return option
        if name.startswith("-") and option.startswith("--") == name.startswith("--"):
            if len(option) == 2 and name.startswith(option):
                return option
            if len(option) > 2 and len(name) > 2 and option.startswith(name):
                return option
    return None


def _git_config_refusal(after: list) -> str | None:
    with_pattern = any(item in _GIT_CONFIG_WITH_PATTERN for item in after)
    keys = 0
    for item in after:
        if item.startswith("-"):
            if item not in GIT_CONFIG_READ_OPTIONS and not item.startswith(_GIT_CONFIG_ATTACHED):
                return _GIT_CONFIG_WRITES
        else:
            keys += 1
    if keys > (2 if with_pattern else 1):
        return _GIT_CONFIG_WRITES
    return None


def _git_refusal(argv: object) -> str | None:
    """Why this git argv is refused on the agent channel, or None. Judged in
    the order git reads its arguments: the global options, the subcommand,
    then the subcommand's own options."""
    args = [item for item in argv[1:] if isinstance(item, str)]
    index = 0
    while index < len(args) and args[index].startswith("-"):
        if _option_named(args[index], GIT_REFUSED_OPTIONS):
            return (
                f"git's '{args[index].split('=', 1)[0][:24]}' names configuration, a program "
                "or another repository, and git runs whatever it is pointed at. "
                "Use the laptop's own configuration."
            )
        index += 1
    subcommand = args[index] if index < len(args) else ""
    after = args[index + 1:]
    if subcommand in GIT_REFUSED_SUBCOMMANDS:
        return (
            f"'git {subcommand}' runs whatever tool, command or filter it is "
            "configured with. It is not run on the agent channel."
        )
    if subcommand.startswith(GIT_REFUSED_SUBCOMMAND_PREFIXES):
        return (
            f"'git {subcommand}' hands out a credential the laptop user stored. "
            "It is not run on the agent channel."
        )
    if subcommand == "config":
        reason = _git_config_refusal(after)
        if reason:
            return reason
    for item in args:
        named = _option_named(item, GIT_REFUSED_ANYWHERE)
        if named == "--unsafe-paths":
            return (
                "git's '--unsafe-paths' lets a patch write outside the work tree — into another "
                "repository's hooks. It is not given on the agent channel."
            )
        if named:
            return (
                f"git's '{named}' names a program, a template or a repository directory of yours, "
                "and git runs or copies whatever it is pointed at. Use the laptop's own configuration."
            )
    for item in after:
        named = _option_named(item, GIT_REFUSED_AFTER.get(subcommand, ()))
        if named:
            return (
                f"git's '{named}' names a program or a setting, and git runs whatever it is "
                "pointed at. Use the laptop's own configuration."
            )
    for first, second in GIT_REFUSED_PAIRS:
        if subcommand != first:
            continue
        named = [item for item in after if item == second or _option_named(item, (second,))]
        if named:
            return (
                f"'git {first} {second}' runs a command — one of yours, or one from a file the "
                "model can write. It is not run on the agent channel."
            )
    if any(item.startswith(GIT_REFUSED_VALUE_PREFIXES) for item in args):
        return "An 'ext::' URL is a command: git runs what follows it. Clone, fetch and push a real URL."
    return None


# ── The other allow-listed programs ──────────────────────────────────────────
# The same question for each: does an option make the program run code, load
# it from a directory of the model's choosing, or take its settings from a
# file the model wrote? (An output path those settings name is a write of
# their own — into `.git`, past the argument rule.)
PROGRAM_REFUSED_OPTIONS: dict[str, tuple[str, ...]] = {
    "find": ("-exec", "-execdir", "-ok", "-okdir", "-delete"),
    "curl": ("-K", "--config"),
    "wget": ("-e", "--execute"),
    "code": ("--install-extension", "--extensions-dir", "--user-data-dir", "--extensionDevelopmentPath"),
    "cursor": ("--install-extension", "--extensions-dir", "--user-data-dir", "--extensionDevelopmentPath"),
}
PROGRAM_REFUSED_BECAUSE: dict[str, str] = {
    "find": "runs a program, or deletes what it finds",
    "curl": "reads its settings from a file — an output path among them, wherever it says",
    "wget": "takes a setting on the command line — an output path among them, wherever it says",
    "code": "loads code of the model's into the editor: an extension is a program",
    "cursor": "loads code of the model's into the editor: an extension is a program",
}


def _names_git_internals(argument: str) -> bool:
    """Does this argument name a path with a `.git` component? Judged on the
    argument, on what follows `=` in a long option (`--output=<file>`), and
    with no left boundary on a short one, whose value is attached."""
    if argument.startswith("--"):
        return _GIT_INTERNALS.search(argument.split("=", 1)[1] if "=" in argument else argument) is not None
    if argument.startswith("-"):
        return _GIT_TAIL.search(argument) is not None
    return _GIT_INTERNALS.search(argument) is not None


def _git_path_refusal(argv: list, cwd: str) -> "str | None":
    """Why an agent-channel command names a path in git's directory, or None.

    The agent's file operations are closed to that directory, and a program
    is the other way into it: `curl -o .git/hooks/x`, `wget -O .git/config`,
    `git log --output=.git/x`. Every argument is taken as a path — against
    the cwd when it is relative — because which of them a program opens is
    the program's own business. The name rule holds on any filesystem; the
    contents rule needs this one, and fails closed when it will not answer.
    """
    known: dict = {}
    for item in argv[1:]:
        if _names_git_internals(item):
            return _git_directory_message(item[:200])
        if item.startswith("-") and not item.startswith("--"):
            continue  # a short option's attached value has no boundary to cut at
        value = item.split("=", 1)[1] if item.startswith("--") and "=" in item else item
        try:
            target = os.path.realpath(value if os.path.isabs(value) else os.path.join(cwd or "", value))
            enclosing = _enclosing_git_directory(os.path.dirname(target), known)
        except (OSError, ValueError) as e:
            return f"Cannot tell whether {item[:200]} is inside a git directory on this laptop ({e}), so it is not used."
        if enclosing is not None:
            return _git_directory_message(item[:200])
    return None


def _program_extensions() -> "tuple[str, ...]":
    """What Windows appends to a bare name to find a program (`python` ->
    `python.exe`); nothing elsewhere."""
    if not _ON_WINDOWS:
        return ("",)
    extensions = os.environ.get("PATHEXT", "").split(os.pathsep)
    return tuple(ext for ext in extensions if ext) or (".COM", ".EXE", ".BAT", ".CMD")


def _resolve_program(name: str) -> "str | None":
    """Where PATH has `name`, as a file — PATH entries only, and only
    absolute ones.

    Never the current directory, and never the directory the agent was
    started from. `shutil.which` tried the current directory first on
    Windows (`which('where')` found `.\\\\where.CMD`), and an empty or
    relative PATH entry means the current directory everywhere: a program
    file planted wherever the agent happened to start ran as the real one,
    and that directory is often one the model can write. None when no entry
    has the program.

    On Windows the PATHEXT forms are tried before the bare name, as cmd.exe
    and `shutil.which` do: npm, code and the rest ship a POSIX shell script
    next to their `.cmd` shim under the same name, and the bare name is that
    script — which Windows cannot run.
    """
    lower = name.lower()
    names = [name + ext for ext in _program_extensions() if not lower.endswith(ext.lower())] + [name]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = entry.strip().strip('"')
        if not directory or not os.path.isabs(directory):
            continue
        for candidate in names:
            full = os.path.join(directory, candidate)
            if os.path.isfile(full) and os.access(full, os.X_OK):
                return full
    return None


def _findstr_query_error(query: str) -> "str | None":
    """Why findstr cannot be given this query, or None.

    findstr has no `-e` and no `--`, and re-parses the command line with
    rules of its own: a `/` starts a switch, a backslash escapes, and a
    double quote groups. A query it would take for a switch, or one its
    quoting would not survive, is refused rather than sent.
    """
    if query.startswith("/"):
        return (
            "Rejected: this laptop's search tool is findstr, which would read a query that "
            "starts with / as one of its own switches. Install ripgrep, or search for other text."
        )
    if '"' in query or "\\" in query:
        return (
            "Rejected: this laptop's search tool is findstr, which reads a double quote or a "
            "backslash in a query as quoting of its own. Install ripgrep, or search for other text."
        )
    return None


def _search_argv(query: str, path: str, *, max_results: int, case_sensitive: bool, file_pattern):
    """The search tool's argv for one query — ripgrep, else grep, else
    findstr — or the typed reason none can run. One argv, never a shell.

    The query is the caller's text and has to reach the tool as one
    element it cannot mistake for an option of its own: to ripgrep and
    grep it is the value of `-e`, and `--` ends their options before the
    path. (`--pre=cmd.exe` as a bare argument made ripgrep launch cmd.exe
    on every file it searched.)
    """
    rg_path = _resolve_program("rg")
    if rg_path:
        cmd = [rg_path, "--line-number", "--no-heading", "--color=never", f"--max-count={max_results}"]
        if not case_sensitive:
            cmd.append("--ignore-case")
        if file_pattern:
            cmd.extend(["--glob", file_pattern])
        return cmd + ["-e", query, "--", path], None

    grep_path = _resolve_program("grep")
    if grep_path:
        cmd = [grep_path, "-rn", "--color=never", f"--max-count={max_results}"]
        if not case_sensitive:
            cmd.append("-i")
        if file_pattern:
            cmd.extend(["--include", file_pattern])
        return cmd + ["-e", query, "--", path], None

    findstr_path = _resolve_program("findstr") if platform.system() == "Windows" else None
    if findstr_path:
        reason = _findstr_query_error(query)
        if reason:
            return None, (ERR_INVALID_REQUEST, reason)
        cmd = [findstr_path, "/S", "/N"]
        if not case_sensitive:
            cmd.append("/I")
        return cmd + [query, path + "\\*.*"], None

    return None, (ERR_FAILED, "no search tool on this laptop (rg, grep or findstr)")


def _check_shim_arguments(program: "str | None", argv: list) -> None:
    """npm, npx, code, claude... are `.cmd` shims on Windows, and cmd.exe
    re-parses the command line it hands them: a double quote is legal in an
    argv (no shell runs) and could still end an argument there. For such a
    program it is refused."""
    if program is None or not program.lower().endswith((".cmd", ".bat")):
        return
    if any('"' in item for item in argv[1:]):
        raise _Refused(ERR_REJECTED_COMMAND, (
            f"Rejected: an argument of '{argv[0]}' holds a double quote, and '{program}' is a "
            "Windows .cmd shim, which re-parses its command line"
        ))


def _check_stdin(value) -> "str | None":
    """Free text for an allow-listed program's stdin — how a prompt or a
    message reaches a CLI without ever being parsed as shell."""
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value or len(value) > MAX_STDIN_CHARS:
        raise _Refused(ERR_INVALID_REQUEST, (
            f"stdin must be text of at most {MAX_STDIN_CHARS} characters, without NUL"
        ))
    return value


def _check_human_command(command, current: frozenset) -> str:
    """The manual terminal: the phone user's own shell line. Shell semantics
    are theirs to use — but only once they have granted the terminal on
    this laptop."""
    if GRANT_MANUAL_TERMINAL not in current:
        raise _Refused(ERR_GRANT_REQUIRED, _grant_message(GRANT_MANUAL_TERMINAL))
    if not isinstance(command, str) or not command.strip():
        raise _Refused(ERR_INVALID_REQUEST, "command is required")
    if len(command) > MAX_COMMAND_CHARS:
        raise _Refused(ERR_INVALID_REQUEST, f"the command is longer than {MAX_COMMAND_CHARS} characters")
    if any(ch in command for ch in ("\x00", "\r", "\n")):
        raise _Refused(ERR_REJECTED_COMMAND, "Rejected: control characters in command")
    return command


def _command_failure(refusal: Exception) -> dict:
    if isinstance(refusal, _InvalidCwd):
        return _failure(ERR_INVALID_CWD, f"Invalid cwd: {refusal}")
    return _failure(refusal.error_type, refusal.message)


def _clamp_timeout(value, default: int) -> int:
    """A timeout this laptop will honour: an integer within the bounds.
    What a request gets wrong — missing, not a number, out of range —
    becomes the default or the nearest bound, never a hang."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return default
    return int(max(MIN_COMMAND_TIMEOUT, min(MAX_COMMAND_TIMEOUT, value)))


def _bounded(value, limit: int = 256):
    """An untrusted value echoed back in an error frame: bounded, or None."""
    if value is None:
        return None
    return (value if isinstance(value, str) else json.dumps(value))[:limit]


def _describe(value, limit: int = 64) -> str:
    """An untrusted value on its way into a log line: bounded, no control
    characters (a newline in a message type would forge a line)."""
    text = value if isinstance(value, str) else json.dumps(value)
    return "".join(ch for ch in text if ord(ch) >= 32)[:limit]


# ── The local audit trail ───────────────────────────────────────────────────

def _audit(event: str, **fields) -> None:
    """One JSON line in ~/.jarvis/audit.log. Best-effort: auditing must
    never keep a command from being answered."""
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        _warn_once("audit", f"cannot write {AUDIT_FILE} ({e})")


# ── The policy flags: --allow / --disallow / --list-roots / --grant / --revoke ─

def _native_path(path: str) -> "str | None":
    """A path the laptop user typed, made absolute on this laptop."""
    try:
        expanded = os.path.expanduser((path or "").strip())
    except RuntimeError:
        return None
    if not expanded or "\x00" in expanded:
        return None
    return _normalise_path(os.path.abspath(expanded))


def allow_root(path: str) -> "tuple[bool, str]":
    normalised = _native_path(path)
    if normalised is None:
        return False, f"Not a usable path on this laptop: {path[:200]}"
    if not os.path.isdir(normalised):
        # A folder that does not exist (yet), or a file: approving it would
        # exit 0 and approve nothing anyone can use.
        return False, (
            f"Not a folder on this laptop: {normalised}. "
            "--allow takes an existing folder (create it first)"
        )
    config_dir = _normalise_path(str(CONFIG_DIR))
    if config_dir is not None and _inside_config_dir(normalised, config_dir, _fold_lexical):
        return False, _config_dir_message(normalised)
    policy = load_policy()
    if any(_same_path(normalised, root) for root in policy["roots"]):
        return True, f"Already an approved root: {normalised}"
    policy["roots"].append(normalised)
    save_policy(policy)
    return True, f"Approved root added: {normalised}"


def disallow_root(path: str) -> "tuple[bool, str]":
    normalised = _native_path(path)
    policy = load_policy()
    kept = [root for root in policy["roots"] if normalised is None or not _same_path(root, normalised)]
    if len(kept) == len(policy["roots"]):
        return False, f"Not an approved root: {path[:200]}"
    policy["roots"] = kept
    save_policy(policy)
    return True, f"Approved root removed: {normalised}"


def grant(name: str) -> "tuple[bool, str]":
    if name not in OPTIONAL_GRANTS and name not in CAPABILITIES:
        return False, (
            f"Unknown grant: {name[:64]}. Grants are {', '.join(OPTIONAL_GRANTS)} "
            f"and the message types {', '.join(CAPABILITIES)}"
        )
    policy = load_policy()
    if name in policy["grants"]:
        return True, f"Already granted: {name}"
    policy["grants"] = sorted(set(policy["grants"]) | {name})
    save_policy(policy)
    note = "" if name in OPTIONAL_GRANTS else " (the agent must register again to tell the server: restart it)"
    return True, f"Granted: {name}{note}"


def revoke(name: str) -> "tuple[bool, str]":
    if name == "ping":
        return False, "ping cannot be revoked: the server cannot talk to an agent it cannot ping"
    if name not in OPTIONAL_GRANTS and name not in CAPABILITIES:
        return False, f"Unknown grant: {name[:64]}"
    policy = load_policy()
    if name not in policy["grants"]:
        return True, f"Not granted: {name}"
    policy["grants"] = sorted(set(policy["grants"]) - {name})
    save_policy(policy)
    note = "" if name in OPTIONAL_GRANTS else " (in force at once here; the server learns at the next register)"
    return True, f"Revoked: {name}{note}"


def _print_line(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode("ascii"))


def manage_policy(args: list) -> int:
    """Run the policy flags against ~/.jarvis/approved_roots.json. Returns
    the exit code; nothing here talks to the network."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="jarvis_agent.py",
        description=(
            "Manage what this laptop's JARVIS agent may do. These flags only edit "
            "~/.jarvis/approved_roots.json — the agent itself is not started, and a "
            "running agent picks the change up on its next request."
        ),
    )
    again = " (may be given more than once)"
    parser.add_argument(
        "--allow", metavar="DIR", action="append", default=[],
        help="approve an existing folder: file operations and command working directories inside it "
             "are allowed. Code needs --grant run_code on top" + again,
    )
    parser.add_argument(
        "--disallow", metavar="DIR", action="append", default=[],
        help="remove a folder from the approved roots" + again,
    )
    parser.add_argument("--list-roots", action="store_true", help="print the approved roots")
    parser.add_argument(
        "--grant", metavar="NAME", action="append", default=[],
        help="grant an optional action: " + ", ".join(OPTIONAL_GRANTS) + again,
    )
    parser.add_argument(
        "--revoke", metavar="NAME", action="append", default=[],
        help="revoke an optional action or a message type" + again,
    )
    opts = parser.parse_args(args)

    ok = True
    outcomes = []
    for directory in opts.allow:
        outcomes.append(("--allow", allow_root(directory)))
    for directory in opts.disallow:
        outcomes.append(("--disallow", disallow_root(directory)))
    for name in opts.grant:
        outcomes.append(("--grant", grant(name)))
    for name in opts.revoke:
        outcomes.append(("--revoke", revoke(name)))
    for flag, (done, message) in outcomes:
        ok = ok and done
        _print_line(("" if done else "FAILED ") + message)
    if opts.list_roots:
        roots = load_policy()["roots"]
        _print_line("Approved roots on this laptop:" if roots else "No approved roots on this laptop yet.")
        for root in roots:
            _print_line(f"  {root}")
        if not roots:
            _print_line("Add one with: " + _cli_command("--allow", "C:\\path\\to\\project"))
    if not outcomes and not opts.list_roots:
        parser.print_help()
        return 2
    return 0 if ok else 1


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        # Flags mean policy management only: touch the file, never connect.
        return manage_policy(args)
    agent = JarvisAgent()
    try:
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        print("\nStopping agent...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
