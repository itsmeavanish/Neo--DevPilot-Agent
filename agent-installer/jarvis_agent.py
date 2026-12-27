#!/usr/bin/env python3
"""
JARVIS Remote Agent - Lightweight Edition
Connect your laptop to JARVIS mobile app.
"""
import asyncio
import json
import os
import platform
import re
import subprocess
import sys
import secrets
import signal
from datetime import datetime, timezone
from pathlib import Path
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

# Bump when the agent/server message protocol changes incompatibly.
# The server logs it (and warns on old agents) but keeps accepting —
# compatibility is managed per-message, not per-connection.
PROTOCOL_VERSION = 2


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
    """Sign a message with HMAC-SHA256 (inline to avoid import dependencies)."""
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
# The agent's own WebSocket URL carries the server API key (?api_key=…), so a
# URL is only ever printed through _redact_urls. Mirrors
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


async def _timeout_report(proc, timeout) -> str:
    """The timeout error, worded only by what is actually known about the
    process: "killed" appears solely when its exit has been confirmed."""
    if proc is None:
        return f"Timeout after {timeout}s"
    if await _kill_and_reap(proc):
        return f"Timeout after {timeout}s (process killed)"
    return f"Timeout after {timeout}s (kill issued; exit not confirmed)"


class JarvisAgent:
    def __init__(self):
        base_url = SERVER_URL.replace("https://", "wss://").replace("http://", "ws://")
        # Use pairing code as device ID - this links app to this specific laptop
        url = f"{base_url}/api/v1/ws/agents/{PAIRING_CODE}"
        api_key = get_api_key()
        if api_key:
            from urllib.parse import quote
            url += f"?api_key={quote(api_key)}"
            self.log("Using API key from JARVIS_API_KEY / ~/.jarvis/api_key")
        self.ws_url = url
        self.name = DEVICE_NAME
        self.running = True
        self.ws = None
        self.session_token = None
        self.hmac_secret = None
        self.capabilities = []
        self.device_token = get_device_token()
        # Set by connect() when the server rejects our device token — retried
        # on a long cool-down instead of the fast loop.
        self.registration_denied = False
        # Serializes WS sends: message handlers run as concurrent tasks, and
        # interleaved partial writes would corrupt the stream.
        self._send_lock = asyncio.Lock()
        # In-flight handler tasks (kept referenced so they aren't GC'd).
        self._tasks: set = set()

    def log(self, msg, level="INFO"):
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] [{level}] {_redact_urls(msg)}")
    async def connect(self):
        self.log(f"Connecting to JARVIS server at {self.ws_url} ...")
        self.registration_denied = False
        try:
            # Generous timeout: the server may be cold-starting (free-tier
            # deploys can take ~60s to answer the first request).
            self.ws = await asyncio.wait_for(
                websockets.connect(self.ws_url, ping_interval=30, close_timeout=10),
                timeout=75
            )
            # Send registration message with pairing code
            reg_msg = {
                "type": "register",
                "hostname": self.name,
                "platform": platform.system(),
                "device_id": PAIRING_CODE,
                "pairing_code": PAIRING_CODE,
                "protocol_version": PROTOCOL_VERSION,
            }
            if self.device_token:
                reg_msg["device_token"] = self.device_token
            await self.ws.send(json.dumps(reg_msg))
            # Wait for confirmation
            response = await asyncio.wait_for(self.ws.recv(), timeout=5)
            data = json.loads(response)
            if data.get("type") == "registered":
                self.session_token = data.get("session_token")
                self.hmac_secret = data.get("hmac_secret")
                self.capabilities = data.get("capabilities", [])
                new_token = data.get("device_token")
                if new_token:
                    save_device_token(new_token)
                    self.device_token = new_token
                    self.log("Device token issued by server and saved to ~/.jarvis/device_token", "INFO")
                hmac_status = "HMAC enabled" if self.hmac_secret else "no HMAC"
                self.log(f"Connected! {data.get('message', '')} ({hmac_status})", "SUCCESS")
                return True
            elif data.get("type") == "registration_denied":
                self.registration_denied = True
                self.log(f"REGISTRATION DENIED: {data.get('message', data.get('reason', 'unknown reason'))}", "ERROR")
                self.log(
                    "The server has pinned this pairing code to another device enrollment. "
                    "Ask the server admin to clear it (DELETE /api/v1/ws/agents/"
                    f"{PAIRING_CODE}/credentials) or generate a fresh pairing code and "
                    "delete ~/.jarvis/pairing_code to re-pair.",
                    "ERROR",
                )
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
        """Send a message, signing it with HMAC if secret is available."""
        if self.hmac_secret:
            payload = _hmac_sign_message(payload, self.hmac_secret)
        async with self._send_lock:
            await self.ws.send(json.dumps(payload))

    async def send_status(self):
        status = {
            "type": "status",
            "hostname": platform.node(),
            "platform": platform.system(),
            "cpu_percent": psutil.cpu_percent(),
            "memory_percent": psutil.virtual_memory().percent,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._send(status)
    async def execute(self, cmd, timeout=120, cwd=None):
        self.log(f"Running: {cmd[:60]}...")
        # Defense in depth: the server canonicalizes agent commands, but
        # this agent never trusts the channel blindly. Embedded control
        # characters are refused outright.
        if any(ch in (cmd or "") for ch in ("\x00", "\r", "\n")):
            return {"success": False, "error": "Rejected: control characters in command", "stdout": "", "stderr": "", "exit_code": -1}
        proc = None
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                shell=True,
                cwd=cwd,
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
            return {"success": False, "error": error, "stdout": "", "stderr": "", "exit_code": -1}
        except Exception as e:
            if proc is not None and proc.returncode is None:
                await _kill_and_reap(proc)
            return {"success": False, "error": str(e), "stdout": "", "stderr": "", "exit_code": -1}

    async def execute_stream(self, cmd, timeout=300, request_id=None):
        """Streaming variant of execute: emit stream_chunk per stdout line and
        a final stream_end. Used by the Claude Code relay for live output."""
        if any(ch in (cmd or "") for ch in ("\x00", "\r", "\n")):
            await self._send({"type": "stream_end", "request_id": request_id,
                              "success": False, "error": "Rejected: control characters",
                              "exit_code": -1, "stderr": ""})
            return
        proc = None
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                shell=True,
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
                              "success": False, "error": error,
                              "exit_code": -1, "stderr": ""})
        except Exception as e:
            if proc is not None and proc.returncode is None:
                await _kill_and_reap(proc)
            await self._send({"type": "stream_end", "request_id": request_id,
                              "success": False, "error": str(e), "exit_code": -1, "stderr": ""})

    async def _reply_directory_list(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        show_hidden = bool(data.get("show_hidden", False))
        path = Path(raw).expanduser()
        try:
            path = path.resolve()
        except OSError:
            pass

        if not path.exists():
            await self._send({
                "type": "directory_listing",
                "request_id": request_id,
                "success": False,
                "error": f"Path not found: {raw}",
                "path": raw,
                "files": [],
                "count": 0,
            })
            return
        if not path.is_dir():
            await self._send({
                "type": "directory_listing",
                "request_id": request_id,
                "success": False,
                "error": f"Not a directory: {path}",
                "path": str(path),
                "files": [],
                "count": 0,
            })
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
            await self._send({
                "type": "directory_listing",
                "request_id": request_id,
                "success": False,
                "error": "Permission denied",
                "path": str(path),
                "files": [],
                "count": 0,
            })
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
            await self._send({
                        "type": "file_content",
                        "request_id": request_id,
                        "success": False,
                        "path": raw,
                        "content": "",
                        "lines": 0,
                        "language": "text",
                        "size": 0,
                        "error": f"File not found: {raw}",
                    })
            return

        try:
            size = path.stat().st_size
        except OSError as e:
            await self._send({
                        "type": "file_content",
                        "request_id": request_id,
                        "success": False,
                        "path": raw,
                        "error": str(e),
                    })
            return

        if size > 5 * 1024 * 1024:
            await self._send({
                        "type": "file_content",
                        "request_id": request_id,
                        "success": False,
                        "path": str(path),
                        "content": "",
                        "lines": 0,
                        "language": _detect_language(str(path)),
                        "size": size,
                        "error": "File too large (>5MB)",
                    })
            return

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            await self._send({
                        "type": "file_content",
                        "request_id": request_id,
                        "success": False,
                        "path": str(path),
                        "error": str(e),
                    })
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
            await self._send({
                        "type": "file_result",
                        "request_id": request_id,
                        "success": False,
                        "path": raw,
                        "error": "content is required",
                    })
            return

        path = Path(raw).expanduser()
        try:
            path = path.resolve()
        except OSError:
            pass

        blocked = self._path_write_blocked(path)
        if blocked:
            await self._send({
                        "type": "file_result",
                        "request_id": request_id,
                        "success": False,
                        "path": raw,
                        "error": blocked,
                    })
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
            await self._send({
                        "type": "file_result",
                        "request_id": request_id,
                        "success": False,
                        "path": str(path),
                        "error": "Permission denied",
                    })
        except OSError as e:
            await self._send({
                        "type": "file_result",
                        "request_id": request_id,
                        "success": False,
                        "path": raw,
                        "error": str(e),
                    })

    async def _reply_project_info(self, data: dict, request_id: str | None):
        raw = (data.get("path") or "").strip()
        path = Path(raw).expanduser()
        if not path.exists() or not path.is_dir():
            await self._send({
                        "type": "project_info_result",
                        "request_id": request_id,
                        "success": False,
                        "path": raw,
                        "error": f"Path not found: {raw}",
                    })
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
            await self._send({
                "type": "search_result",
                "request_id": request_id,
                "success": False,
                "error": "Empty search query",
                "results": [],
                "total_matches": 0,
            })
            return

        path = Path(search_path).expanduser()
        if not path.exists():
            await self._send({
                "type": "search_result",
                "request_id": request_id,
                "success": False,
                "error": f"Path not found: {search_path}",
                "results": [],
                "total_matches": 0,
            })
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
            await self._send({
                "type": "search_result",
                "request_id": request_id,
                "success": False,
                "error": "Search timed out after 30s",
                "results": [],
                "total_matches": 0,
            })
            return
        except Exception as e:
            await self._send({
                "type": "search_result",
                "request_id": request_id,
                "success": False,
                "error": str(e),
                "results": [],
                "total_matches": 0,
            })
            return

        await self._send({
            "type": "search_result",
            "request_id": request_id,
            "success": True,
            "results": results,
            "total_matches": len(results),
        })

    async def handle_message(self, msg):
        try:
            data = json.loads(msg)
            msg_type = data.get("type")
            request_id = data.get("request_id")

            # Authenticate message
            if data.get("session_token") != self.session_token:
                self.log(f"Unauthorized message received (invalid token): {msg_type}", "ERROR")
                # Still reply with an error if there's a request_id
                if request_id:
                    await self._send({
                        "type": "error",
                        "request_id": request_id,
                        "success": False,
                        "error": "Unauthorized: invalid session token"
                    })
                return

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
                )

            elif msg_type == "status_request":
                await self.send_status()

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

        except Exception as e:
            self.log(f"Error: {e}", "ERROR")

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

    async def run(self):
        print("\n" + "="*50)
        print("       JARVIS Remote Agent")
        print("="*50)
        print(f"Laptop: {self.name}")
        print(f"Server: {SERVER_URL}")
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
                    if self.registration_denied:
                        # Will not fix itself in seconds — long cool-down.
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
                    await asyncio.sleep(delay)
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
