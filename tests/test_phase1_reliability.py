"""
Phase 1 reliability tests: agent staleness sweep + pings, FreeLLM tool-message
passthrough, durable chat DB path.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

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

def _load_agent_module(tmp_path, monkeypatch):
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
        return agent, sent

    def test_execute_stream_emits_chunks_and_end(self, tmp_path, monkeypatch):
        mod = _load_agent_module(tmp_path, monkeypatch)
        agent, sent = self._bare_agent(mod)
        asyncio.run(agent.execute_stream(
            "echo line1 && echo line2", timeout=20, request_id="r1"))
        chunks = [m for m in sent if m["type"] == "stream_chunk"]
        ends = [m for m in sent if m["type"] == "stream_end"]
        # cmd's `echo line1 &&` keeps the pre-&& space — compare stripped
        assert [c["data"].strip() for c in chunks] == ["line1", "line2"]
        assert ends and ends[0]["success"] is True and ends[0]["exit_code"] == 0

    def test_execute_stream_timeout_kills_and_reports(self, tmp_path, monkeypatch):
        mod = _load_agent_module(tmp_path, monkeypatch)
        agent, sent = self._bare_agent(mod)
        if mod.platform.system() != "Windows":
            pytest.skip("windows-specific sleep command")
        asyncio.run(agent.execute_stream(
            "ping -n 30 127.0.0.1 > nul", timeout=2, request_id="r2"))
        ends = [m for m in sent if m["type"] == "stream_end"]
        assert ends and ends[0]["success"] is False
        assert "killed" in ends[0]["error"].lower()

    def test_execute_timeout_kills_process(self, tmp_path, monkeypatch):
        mod = _load_agent_module(tmp_path, monkeypatch)
        agent, _ = self._bare_agent(mod)
        if mod.platform.system() != "Windows":
            pytest.skip("windows-specific ping command")
        result = asyncio.run(agent.execute("ping -n 30 127.0.0.1 > nul", timeout=2))
        assert result["success"] is False
        assert "killed" in result["error"].lower()

    def test_decode_output_cascades_codepages(self, tmp_path, monkeypatch):
        mod = _load_agent_module(tmp_path, monkeypatch)
        assert mod._decode_output("héllo".encode("utf-8")) == "héllo"
        assert mod._decode_output(b"\xe9t\xe9") == "été"  # cp1252
        assert mod._decode_output(b"") == ""
        # Byte sequences invalid in every cascade encoding still decode with
        # replacement instead of raising.
        assert mod._decode_output(b"\xfe\xff\x81") is not None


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
