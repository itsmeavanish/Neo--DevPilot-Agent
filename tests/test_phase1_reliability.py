"""
Laptop Agent + registry reliability: staleness sweep + pings, the agent's
execute engine and process-tree kill, credential-free agent logs, FreeLLM
tool-message passthrough, durable chat DB path.
"""

import asyncio
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psutil
import pytest

from jarvis.config import get_settings


# ─────────────────────────────────────────────────────────────────────────────
# Agent registry: ping + staleness sweep
# ─────────────────────────────────────────────────────────────────────────────

class FakeWS:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send_text(self, data):
        if self.fail:
            raise ConnectionError("socket dead")
        self.sent.append(data)

    async def close(self):
        pass


def _registered(device_id, heartbeat_age_s=None):
    """A fully capable, online agent (every message type the Backend can send)."""
    from jarvis.devices import protocol
    from jarvis.devices.agent_registry import AgentRegistry
    reg = AgentRegistry()
    ws = FakeWS()
    agent = asyncio.run(reg.register_agent(
        device_id=device_id, hostname="H", platform="Windows", websocket=ws,
        protocol_version=protocol.PROTOCOL_VERSION, agent_version="test",
        capabilities=protocol.REQUEST_TYPES,
    ))
    if heartbeat_age_s is not None:
        agent.last_heartbeat = (
            datetime.now(timezone.utc) - timedelta(seconds=heartbeat_age_s)
        ).isoformat()
    return reg, agent, ws


class TestStalenessSweep:
    def test_stale_agent_marked_offline(self):
        reg, agent, _ = _registered("STALE01", heartbeat_age_s=600)
        assert reg.sweep_stale_agents(max_silence_seconds=120) == ["STALE01"]
        assert agent.status == "offline"

    def test_fresh_agent_stays_online(self):
        reg, agent, _ = _registered("FRESH1", heartbeat_age_s=10)
        assert reg.sweep_stale_agents(max_silence_seconds=120) == []
        assert agent.status == "online"

    def test_never_heartbeatted_agent_judged_by_registration_time(self):
        reg, agent, _ = _registered("QUIET01")
        agent.last_heartbeat = None
        agent.registered_at = (
            datetime.now(timezone.utc) - timedelta(seconds=5000)
        ).isoformat()
        assert "QUIET01" in reg.sweep_stale_agents(max_silence_seconds=120)
        assert agent.status == "offline"

    def test_offline_agent_fails_fast_not_full_timeout(self):
        reg, agent, _ = _registered("SLOW01", heartbeat_age_s=999)
        reg.sweep_stale_agents(max_silence_seconds=120)
        result = asyncio.run(reg.send_agent_request("SLOW01", {"type": "file_read", "path": "x"}))
        assert result.get("_offline") is True


class TestPingAgent:
    def test_ping_sent_with_session_token(self):
        reg, agent, ws = _registered("PING01")
        ok = asyncio.run(reg.ping_agent("PING01"))
        assert ok
        sent = json.loads(ws.sent[0])
        assert sent["type"] == "ping"
        assert sent["session_token"] == agent.session_token

    def test_dead_socket_marks_offline(self):
        reg, agent, _ = _registered("DEAD01")
        agent.websocket = FakeWS(fail=True)
        assert not asyncio.run(reg.ping_agent("DEAD01"))
        assert agent.status == "offline"

    def test_ping_all_counts_only_successes(self):
        from jarvis.devices import protocol
        reg, agent_ok, _ = _registered("OKAY01")
        asyncio.run(reg.register_agent(
            device_id="BAD001", hostname="H2", platform="Linux", websocket=FakeWS(fail=True),
            protocol_version=protocol.PROTOCOL_VERSION, agent_version="test",
            capabilities=protocol.REQUEST_TYPES,
        ))
        sent = asyncio.run(reg.ping_all())
        assert sent == 1
        assert agent_ok.status == "online"


# ─────────────────────────────────────────────────────────────────────────────
# FreeLLM: tool-loop message passthrough
# ─────────────────────────────────────────────────────────────────────────────

class TestApiMessagesPassthrough:
    def test_tool_calls_and_tool_role_forwarded(self):
        from jarvis.llm.providers.freellm import FreeLLMClient
        msgs = [
            {"role": "user", "content": "list files"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "list_directory", "arguments": '{"path": "C:\\\\"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "file a\nfile b"},
            {"role": "assistant", "content": "done"},
        ]
        out = FreeLLMClient._api_messages(msgs, "be helpful")
        assert out[0] == {"role": "system", "content": "be helpful"}
        assert out[1] == {"role": "user", "content": "list files"}
        assert out[2]["tool_calls"][0]["id"] == "call_1"
        assert out[3]["role"] == "tool" and out[3]["tool_call_id"] == "call_1"
        assert out[4] == {"role": "assistant", "content": "done"}

    def test_plain_messages_flattened(self):
        from jarvis.llm.providers.freellm import FreeLLMClient
        msgs = [{"role": "user", "content": "hi", "internal_noise": {"x": 1}}]
        out = FreeLLMClient._api_messages(msgs, None)
        assert out == [{"role": "user", "content": "hi"}]


# ─────────────────────────────────────────────────────────────────────────────
# Laptop agent: execute engine (imported as a standalone module)
# ─────────────────────────────────────────────────────────────────────────────

def load_agent_module(tmp_path, monkeypatch):
    """Import agent-installer/jarvis_agent.py with HOME redirected so it
    never touches the real ~/.jarvis."""
    import importlib.util
    from pathlib import Path
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    agent_file = Path(__file__).resolve().parents[1] / "agent-installer" / "jarvis_agent.py"
    spec = importlib.util.spec_from_file_location("jarvis_agent_under_test", str(agent_file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ─────────────────────────────────────────────────────────────────────────────
# Laptop Agent: timed-out commands are killed root to leaf
# ─────────────────────────────────────────────────────────────────────────────

_KILL_TIMEOUT_S = 5


def _human(command: str, timeout: int = 20) -> dict:
    """An execute frame the way the phone's manual terminal sends one."""
    return {"origin": "human", "command": command, "timeout": timeout}


def _sleeper_command(marker: str) -> str:
    """A long-running command shaped like `npm run dev`: a shell blocking on a
    child it started. The child carries `marker` in its argv so a test can ask
    whether it is still alive. Same shape on cmd.exe and on /bin/sh."""
    sleeper = f'"{sys.executable}" -c "import time; time.sleep(60)" -- {marker}'
    if sys.platform == "win32":
        return f'start /b "" {sleeper} & ping -n 60 127.0.0.1 > nul'
    return f'{sleeper} & wait'


def _process_with(marker: str) -> bool:
    """Is the marked child still running? Matched against whole argv entries:
    the shell's own command line embeds the marker too, so a substring match
    would be satisfied by the shell alone."""
    for proc in psutil.process_iter(["cmdline"]):
        try:
            if marker in (proc.info["cmdline"] or []):
                return True
        except psutil.Error:
            continue
    return False


def _kill_marked(marker: str) -> None:
    """Test cleanup: really kill the marked child and the shell hosting it."""
    for proc in psutil.process_iter(["cmdline"]):
        try:
            if marker in (proc.info["cmdline"] or []):
                shell = proc.parent()
                if shell is not None and marker in " ".join(shell.cmdline()):
                    shell.kill()
                proc.kill()
        except psutil.Error:
            continue


def _wait_until(condition, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


class _AgentCall:
    """Runs an agent coroutine on a worker thread (its own event loop) so a
    test can watch the process tree while the command is still running."""

    def __init__(self, coro):
        self._coro = coro
        self.result = None
        self._thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        self.result = asyncio.run(self._coro)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._thread.join(timeout=60)
        assert not self._thread.is_alive(), "agent call did not return"


class TestAgentExecuteEngine:
    def _bare_agent(self, mod):
        agent = mod.JarvisAgent.__new__(mod.JarvisAgent)
        agent.hmac_secret = None
        agent.ws = None
        agent._send_lock = asyncio.Lock()
        sent = []

        async def fake_send(payload):
            sent.append(payload)
        agent._send = fake_send
        # These commands are typed into the phone's manual terminal: a shell
        # line, which the laptop runs only once its user granted the terminal.
        assert mod.main(["--grant", "manual_terminal"]) == 0
        return agent, sent

    def test_execute_stream_emits_chunks_and_end(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, sent = self._bare_agent(mod)
        asyncio.run(agent.execute_stream(
            _human("echo line1 && echo line2", timeout=20), request_id="r1"))
        chunks = [m for m in sent if m["type"] == "stream_chunk"]
        ends = [m for m in sent if m["type"] == "stream_end"]
        # cmd's `echo line1 &&` keeps the pre-&& space — compare stripped
        assert [c["data"].strip() for c in chunks] == ["line1", "line2"]
        assert ends and ends[0]["success"] is True and ends[0]["exit_code"] == 0

    def test_execute_stream_timeout_kills_and_reports(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, sent = self._bare_agent(mod)
        marker = f"jarvis-kill-test-{uuid4().hex}"
        call = _AgentCall(agent.execute_stream(
            _human(_sleeper_command(marker), timeout=_KILL_TIMEOUT_S), request_id="r2"))
        with call:
            assert _wait_until(lambda: _process_with(marker)), "long-running child never started"
        ends = [m for m in sent if m["type"] == "stream_end"]
        assert ends and ends[0]["success"] is False
        assert ends[0]["error"].endswith("(process killed)")
        assert _wait_until(lambda: not _process_with(marker)), \
            "the timed-out command's child outlived it"

    def test_execute_timeout_kills_process(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, _ = self._bare_agent(mod)
        marker = f"jarvis-kill-test-{uuid4().hex}"
        call = _AgentCall(agent.execute(_human(_sleeper_command(marker), timeout=_KILL_TIMEOUT_S)))
        with call:
            assert _wait_until(lambda: _process_with(marker)), "long-running child never started"
        result = call.result
        assert result["success"] is False
        assert result["error"].endswith("(process killed)")
        assert _wait_until(lambda: not _process_with(marker)), \
            "the timed-out command's child outlived it"

    def test_execute_timeout_does_not_claim_an_unconfirmed_kill(self, tmp_path, monkeypatch):
        """When the process outlives the kill, the report must say so instead
        of asserting 'process killed'."""
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, _ = self._bare_agent(mod)
        marker = f"jarvis-kill-test-{uuid4().hex}"
        # Neutralise the platform's kill primitive so the command survives the
        # timeout — the situation the report has to describe honestly.
        if sys.platform == "win32":
            monkeypatch.setattr(mod.subprocess, "run", lambda *args, **kwargs: None)
        else:
            monkeypatch.setattr(mod.os, "killpg", lambda *args: None)

        async def scenario():
            result = await agent.execute(_human(_sleeper_command(marker), timeout=1))
            survived = _process_with(marker)
            # Tidy up while this loop is still open, so the child's exit is
            # delivered to it instead of to a closed loop.
            _kill_marked(marker)
            await asyncio.sleep(0.1)
            return result, survived

        try:
            result, survived = asyncio.run(scenario())
        finally:
            _kill_marked(marker)  # only matters if the scenario raised
        assert result["success"] is False
        assert "Timeout after 1s" in result["error"]
        assert "process killed" not in result["error"]
        assert "not confirmed" in result["error"]
        assert survived, "the command was expected to survive the neutered kill"

    def test_decode_output_cascades_codepages(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        assert mod._decode_output("héllo".encode("utf-8")) == "héllo"
        assert mod._decode_output(b"\xe9t\xe9") == "été"  # cp1252
        assert mod._decode_output(b"") == ""
        # Byte sequences invalid in every cascade encoding still decode with
        # replacement instead of raising.
        assert mod._decode_output(b"\xfe\xff\x81") is not None


class TestAgentNeverLogsItsKey:
    """The agent's Admin key travels as the `X-API-Key` header of its
    WebSocket handshake (#24) — it used to be the `?api_key=` of its URL.
    The laptop's console — often screenshotted or pasted into a chat — must
    never show it, and now neither must the URL it connects with."""

    KEY = "test-secret-key-123"
    HOST_AND_PATH = "neo-api-oths.onrender.com/api/v1/ws/agents/"

    def _agent(self, tmp_path, monkeypatch, exc_factory=None):
        """A real JarvisAgent built with JARVIS_API_KEY set; the network is the
        only thing replaced — it raises whatever `exc_factory(url)` returns."""
        monkeypatch.setenv("JARVIS_API_KEY", self.KEY)
        mod = load_agent_module(tmp_path, monkeypatch)
        if exc_factory is not None:
            async def fake_connect(url, **kwargs):
                raise exc_factory(url)

            monkeypatch.setattr(mod.websockets, "connect", fake_connect)
        return mod, mod.JarvisAgent()

    @pytest.mark.parametrize(
        "exc_factory",
        [
            lambda url: OSError("connection refused"),
            lambda url: asyncio.TimeoutError(),
            lambda url: RuntimeError(f"handshake rejected for {url}"),  # a library may echo the URL
        ],
        ids=["refused", "timeout", "exception-echoes-the-url"],
    )
    def test_connection_log_lines_never_show_the_key(self, tmp_path, monkeypatch, capsys, exc_factory):
        _mod, agent = self._agent(tmp_path, monkeypatch, exc_factory)

        assert asyncio.run(agent.connect()) is False

        out = capsys.readouterr().out
        assert self.KEY not in out
        assert "api_key=" not in out  # the URL never carried it, so nothing echoes it
        # Still a useful line: it says which server and which path it tried.
        assert self.HOST_AND_PATH in out

    def test_the_url_it_connects_with_carries_no_key(self, tmp_path, monkeypatch):
        """The header is where the key goes (test_message_signing.py proves it
        arrives there); the URL is something proxies and access logs keep."""
        mod, agent = self._agent(tmp_path, monkeypatch)

        assert "api_key" not in agent.ws_url and self.KEY not in agent.ws_url
        assert agent.ws_url.endswith(f"/agents/{mod.PAIRING_CODE}")

    def test_without_a_key_the_url_and_log_are_untouched(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("JARVIS_API_KEY", raising=False)
        mod = load_agent_module(tmp_path, monkeypatch)
        agent = mod.JarvisAgent()

        agent.log(f"Connecting to {agent.ws_url}")

        assert agent.ws_url.endswith(f"/agents/{mod.PAIRING_CODE}")
        assert f"Connecting to {agent.ws_url}" in capsys.readouterr().out

    def test_only_credential_parameters_are_masked(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("JARVIS_API_KEY", raising=False)
        mod = load_agent_module(tmp_path, monkeypatch)
        agent = mod.JarvisAgent()

        agent.log("GET https://api.test/v1?timeout=60&token=AbCdEf1234567890&page=2 done")

        out = capsys.readouterr().out
        assert out.strip().endswith("GET https://api.test/v1?timeout=60&token=[REDACTED]&page=2 done")


class TestAgentUrlSanitizerParity:
    """The Laptop Agent cannot import from src/, so it carries its own copy of
    the server's URL rule (`jarvis.security.redact.redact_url`). The two
    drifted once — a header name was masked on one side only — so one URL set
    goes through both here, and the outputs must be identical."""

    URLS = [
        "wss://neo-api.example/api/v1/ws/agents/E69B43?api_key=test-secret-key-123",
        "https://router.example/v1/models?key=freellmapi-FAKE0000&model=auto",
        "https://alice:hunter2hunter2@host/repo.git",
        "https://alice@host/repo.git",
        "https://host/cb?x-sig=AbCdEf12&x-auth=AbCdEf12&phone_id=3f2b8c1e-9d4&page=2",
        "postgres://user:hunter2hunter2@db:5432/app?sslmode=require",
        "https://api.test/v1?timeout=60&token=AbCdEf1234567890&page=2",
        "https://api.test/v1/model?ordering=-created_at&max_tokens=8000",
    ]

    @pytest.mark.parametrize("url", URLS)
    def test_both_sides_agree(self, tmp_path, monkeypatch, url):
        from jarvis.security.redact import redact_url

        agent = load_agent_module(tmp_path, monkeypatch)

        assert agent._redact_url(url) == redact_url(url)

    def test_and_the_agreed_output_is_this(self, tmp_path, monkeypatch):
        """Parity of two no-ops would be worthless: the rule must also mask."""
        agent = load_agent_module(tmp_path, monkeypatch)
        urls = self.URLS

        assert agent._redact_url(urls[4]) == (
            "https://host/cb?x-sig=[REDACTED]&x-auth=[REDACTED]&phone_id=[REDACTED]&page=2"
        )
        assert agent._redact_url(urls[2]) == "https://alice:[REDACTED]@host/repo.git"
        assert agent._redact_url(urls[3]) == "https://[REDACTED]@host/repo.git"  # no password part: a bare token
        assert agent._redact_url(urls[7]) == urls[7]  # nothing to hide


# ─────────────────────────────────────────────────────────────────────────────
# Durable chat DB under data_dir
# ─────────────────────────────────────────────────────────────────────────────

class TestChatDbLocation:
    def test_db_path_follows_data_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
        get_settings.cache_clear()
        from jarvis.chat import history
        assert history._default_db_path() == tmp_path / "chat.db"
        get_settings.cache_clear()
