#!/usr/bin/env python3
"""
JARVIS Remote Agent - Lightweight Edition
Connect your laptop to JARVIS mobile app.
"""
import asyncio
import inspect
import ipaddress
import json
import os
import platform
import re
import subprocess
import sys
import secrets
import signal
import time
from collections import OrderedDict
from datetime import datetime
from enum import Enum
from pathlib import Path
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
PROTOCOL_VERSION = 3
# Shown to the phone/ops in the device list — bump with each agent release.
# 3.1: signed + sequenced frames, WSS only, Admin key in a header, request ledger.
AGENT_VERSION = "3.1.0"
# Every message type this agent handles — sent as its capabilities at
# `register`. The server sends nothing else. Keep in step with the dispatch
# table in handle_message(): tests/test_protocol_handshake.py checks both.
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
        "capabilities": list(CAPABILITIES),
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
    is named a replay by its sequence, however old it is. A signed frame with
    no `seq` is from a Backend that predates sequencing and is accepted —
    protocol 3 kept it that way.
    """
    if not isinstance(frame, dict):
        return None, ("unreadable", None)
    if not shared_secret or not frame.get("_hmac_signature") or not frame.get("_hmac_timestamp"):
        return None, ("unsigned", None)
    if not _hmac_signature_genuine(frame, shared_secret):
        return None, ("bad_signature", None)
    if "seq" in frame:
        seq = frame["seq"]
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= last_seq:
            return None, ("bad_sequence", None)
    else:
        seq = None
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


def _working_dir(cwd) -> "str | None":
    """The directory a command must run in, or None for the agent's own.

    Only this laptop can see its own filesystem, so this is where a `cwd` is
    judged. It has to be absolute — a relative one would resolve against
    wherever the agent happened to be started, and the autostart task and a
    manual launch do not start in the same place — and it has to name an
    existing directory. `~` is expanded here, not on the server. Anything
    else raises _InvalidCwd: a cwd the server should not have sent is
    answered, never left to time out.
    """
    if cwd is None:
        return None
    if not isinstance(cwd, str) or not cwd.strip():
        raise _InvalidCwd("must be a non-empty path")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in cwd):
        raise _InvalidCwd("contains control characters")
    try:
        path = Path(cwd).expanduser()
        if not path.is_absolute():
            raise _InvalidCwd("must be an absolute path")
        if not path.is_dir():
            raise _InvalidCwd(f"not an existing directory: {cwd[:256]}")
    except _InvalidCwd:
        raise
    except (RuntimeError, OSError, ValueError) as e:
        # `~nobody` (no such home), a path the OS rejects outright.
        raise _InvalidCwd(f"cannot be used as a directory ({e})") from e
    return str(path)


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
        # left still goes through the URL sanitiser (#53).
        if self._api_key:
            msg = str(msg).replace(self._api_key, "<api-key>")
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] [{level}] {_redact_urls(msg)}")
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

    async def execute(self, cmd, timeout=120, cwd=None):
        """Run a shell command, optionally inside `cwd` (a directory on this
        laptop). Failures are typed: `error_type` says which kind."""
        self.log(f"Running: {cmd[:60]}...")
        # Defense in depth: the server canonicalizes agent commands, but
        # this agent never trusts the channel blindly. Embedded control
        # characters are refused outright.
        if any(ch in (cmd or "") for ch in ("\x00", "\r", "\n")):
            return _failure(ERR_REJECTED_COMMAND, "Rejected: control characters in command")
        try:
            workdir = _working_dir(cwd)
        except _InvalidCwd as e:
            return _failure(ERR_INVALID_CWD, f"Invalid cwd: {e}")
        proc = None
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                shell=True,
                cwd=workdir,
                **_OWN_SESSION,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
            return {
                "success": proc.returncode == 0,
                "stdout": _decode_output(stdout),
                "stderr": _decode_output(stderr),
                "exit_code": proc.returncode,
            }
        except asyncio.TimeoutError:
            error = await _timeout_report(proc, timeout)
            return _failure(ERR_TIMEOUT, error)
        except Exception as e:
            if proc is not None and proc.returncode is None:
                await _kill_and_reap(proc)
            return _failure(_spawn_error_type(e, cwd), str(e))

    async def execute_stream(self, cmd, timeout=300, request_id=None, cwd=None):
        """Streaming variant of execute: emit stream_chunk per stdout line and
        a final stream_end. Used by the Claude Code relay for live output."""
        if any(ch in (cmd or "") for ch in ("\x00", "\r", "\n")):
            await self._send({"type": "stream_end", "request_id": request_id,
                              **_failure(ERR_REJECTED_COMMAND, "Rejected: control characters")})
            return
        try:
            workdir = _working_dir(cwd)
        except _InvalidCwd as e:
            await self._send({"type": "stream_end", "request_id": request_id,
                              **_failure(ERR_INVALID_CWD, f"Invalid cwd: {e}")})
            return
        proc = None
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                shell=True,
                cwd=workdir,
                **_OWN_SESSION,
            )
            stderr_task = asyncio.create_task(proc.stderr.read())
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
                await self._send({
                    "type": "stream_chunk",
                    "request_id": request_id,
                    "data": _decode_output(line).rstrip("\r\n"),
                })
            await proc.wait()
            await self._send({
                "type": "stream_end",
                "request_id": request_id,
                "success": proc.returncode == 0,
                "stderr": _decode_output(await stderr_task),
                "exit_code": proc.returncode,
            })
        except asyncio.TimeoutError:
            error = await _timeout_report(proc, timeout)
            await self._send({"type": "stream_end", "request_id": request_id,
                              **_failure(ERR_TIMEOUT, error)})
        except Exception as e:
            if proc is not None and proc.returncode is None:
                await _kill_and_reap(proc)
            await self._send({"type": "stream_end", "request_id": request_id,
                              **_failure(_spawn_error_type(e, cwd), str(e))})

    async def _reply_directory_list(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        show_hidden = bool(data.get("show_hidden", False))
        path = Path(raw).expanduser()
        try:
            path = path.resolve()
        except OSError:
            pass

        if not path.exists():
            await self._send(_reply_failure(
                "directory_listing", request_id, ERR_NOT_FOUND, f"Path not found: {raw}",
                path=raw, files=[], count=0,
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
        path = Path(raw).expanduser()

        if not path.exists() or not path.is_file():
            await self._send(_reply_failure(
                "file_content", request_id, ERR_NOT_FOUND, f"File not found: {raw}",
                path=raw, content="", lines=0, language="text", size=0,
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
                    "path": str(path.resolve() if path.exists() else path),
                    "content": content,
                    "lines": len(all_lines),
                    "language": _detect_language(str(path)),
                    "size": size,
                })

    def _path_write_blocked(self, path: Path) -> str | None:
        norm = str(path).replace("/", "\\").lower()
        blocked = [
            "c:\\windows",
            "c:\\program files",
            "c:\\program files (x86)",
            "/etc",
            "/usr",
            "/bin",
            "/sbin",
        ]
        for prefix in blocked:
            if norm.startswith(prefix.replace("/", "\\")):
                return f"Cannot write to protected directory: {prefix}"
        return None

    async def _reply_file_write(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        content = data.get("content")
        create_backup = bool(data.get("create_backup", True))

        if content is None:
            await self._send(_reply_failure(
                "file_result", request_id, ERR_INVALID_REQUEST, "content is required", path=raw,
            ))
            return

        path = Path(raw).expanduser()
        try:
            path = path.resolve()
        except OSError:
            pass

        blocked = self._path_write_blocked(path)
        if blocked:
            await self._send(_reply_failure(
                "file_result", request_id, ERR_PERMISSION_DENIED, blocked, path=raw,
            ))
            return

        backup_path = None
        try:
            if create_backup and path.is_file():
                import shutil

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
            await self._send(_reply_failure("file_result", request_id, ERR_IO_ERROR, str(e), path=raw))

    async def _reply_project_info(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        path = Path(raw).expanduser()
        if not path.exists():
            await self._send(_reply_failure(
                "project_info_result", request_id, ERR_NOT_FOUND, f"Path not found: {raw}", path=raw,
            ))
            return
        if not path.is_dir():
            await self._send(_reply_failure(
                "project_info_result", request_id, ERR_NOT_A_DIRECTORY, f"Not a directory: {raw}", path=raw,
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
        try:
            for item in p.rglob("*"):
                if item.is_file() and item.suffix.lower() in code_extensions:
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
        search_path = (data.get("path") or ".").strip()
        max_results = int(data.get("max_results") or 50)
        case_sensitive = bool(data.get("case_sensitive", False))
        file_pattern = data.get("file_pattern")  # e.g. "*.py"

        if not query:
            await self._send(_reply_failure(
                "search_result", request_id, ERR_INVALID_REQUEST, "Empty search query",
                results=[], total_matches=0,
            ))
            return

        path = Path(search_path).expanduser()
        if not path.exists():
            await self._send(_reply_failure(
                "search_result", request_id, ERR_NOT_FOUND, f"Path not found: {search_path}",
                results=[], total_matches=0,
            ))
            return

        results = []
        try:
            # Try ripgrep first, fall back to grep/findstr
            import shutil as _shutil
            rg_path = _shutil.which("rg")
            grep_path = _shutil.which("grep")

            if rg_path:
                cmd = [rg_path, "--line-number", "--no-heading", "--color=never",
                       f"--max-count={max_results}"]
                if not case_sensitive:
                    cmd.append("--ignore-case")
                if file_pattern:
                    cmd.extend(["--glob", file_pattern])
                cmd.extend([query, str(path)])
            elif grep_path:
                cmd = [grep_path, "-rn", "--color=never",
                       f"--max-count={max_results}"]
                if not case_sensitive:
                    cmd.append("-i")
                if file_pattern:
                    cmd.extend(["--include", file_pattern])
                cmd.extend([query, str(path)])
            elif platform.system() == "Windows":
                # Fallback: findstr on Windows
                flags = "/S /N"
                if not case_sensitive:
                    flags += " /I"
                cmd_str = f'findstr {flags} "{query}" "{str(path)}\\*.*"'
                proc = await asyncio.create_subprocess_shell(
                    cmd_str,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
                output = stdout.decode("utf-8", errors="replace")
                for line in output.splitlines()[:max_results]:
                    # findstr: filename:linenum:content
                    parts = line.split(":", 2)
                    if len(parts) >= 3:
                        results.append({
                            "file": parts[0],
                            "line": int(parts[1]) if parts[1].isdigit() else 0,
                            "content": parts[2].strip(),
                            "match_start": 0,
                            "match_end": 0,
                        })
                await self._send({
                    "type": "search_result",
                    "request_id": request_id,
                    "success": True,
                    "results": results,
                    "total_matches": len(results),
                })
                return
            else:
                cmd = ["grep", "-rn", query, str(path)]

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            output = stdout.decode("utf-8", errors="replace")

            for line in output.splitlines()[:max_results]:
                # rg/grep: filename:linenum:content
                parts = line.split(":", 2)
                if len(parts) >= 3:
                    results.append({
                        "file": parts[0],
                        "line": int(parts[1]) if parts[1].isdigit() else 0,
                        "content": parts[2].strip(),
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
        # session's secret, that replays an older sequence number, or whose
        # clock skew makes it unverifiable; and no request id runs twice.
        # The gate runs before the first await, so concurrent handler tasks
        # still judge frames in arrival order.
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
        if seq is not None:
            self._inbound_seq = seq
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

            elif msg_type == "execute":
                result = await self.execute(
                    data.get("command", ""),
                    data.get("timeout", 120),
                    cwd=data.get("cwd"),
                )
                result["type"] = "result"
                result["request_id"] = request_id
                await self._send(result)

            elif msg_type == "execute_stream":
                await self.execute_stream(
                    data.get("command", ""),
                    data.get("timeout", 300),
                    request_id=request_id,
                    cwd=data.get("cwd"),
                )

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
                # Capabilities hold on this end too: the server promised to
                # send only what this agent declared at register.
                self.log(f"Refusing message type this agent does not handle: {msg_type}", "WARN")
                if request_id:
                    await self._send(_reply_failure(
                        "error", request_id, ERR_UNSUPPORTED_CAPABILITY,
                        f"Agent {AGENT_VERSION} does not handle '{msg_type}'",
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
        `unauthorized`, the way a wrong session token used to be; a replay
        gets nothing, so the original request is not answered twice.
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
                        import random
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
                import random
                delay = min(60.0, 5.0 * (1.7 ** max(0, failures - 3))) + random.uniform(0, 2)
                self.log(f"Unexpected error: {e} — retrying in {delay:.0f}s", "ERROR")

            if self.running and delay > 0:
                try:
                    await _pause(delay)
                except KeyboardInterrupt:
                    self.running = False

def main():
    agent = JarvisAgent()
    try:
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        print("\nStopping agent...")

if __name__ == "__main__":
    main()
