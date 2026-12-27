"""
Where redaction is applied: audit rows, the pairing / registration log call
sites, and the agent-stream SSE payload.

Secrets below are deliberately fake, low-entropy placeholders — the same tree
is scanned by gitleaks in CI.
"""

import json
import logging

import pytest
from fastapi.testclient import TestClient

from jarvis.config import get_settings
from jarvis.security.redact import REDACTED

# Every secret in this file is a deliberately fake, LOW-ENTROPY placeholder:
# gitleaks scans this tree too (see .gitleaks.toml) and flags realistic fixtures.

# Shape of the Router's keys. Not a real key.
FAKE_ROUTER_KEY = "freellmapi-FAKE00000000000000000000000000000000000000000000000000000000"


@pytest.fixture()
def fresh_data_dir(tmp_path, monkeypatch):
    """pydantic-settings reads env, not monkeypatched attributes — so the data
    dir is redirected through JARVIS_DATA_DIR."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _audit_rows(data_dir) -> list[dict]:
    lines = (data_dir / "audit.log").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]  # every row must still parse


@pytest.fixture
def jarvis_logs(caplog):
    """jarvis loggers own a handler and never propagate, so caplog sees nothing
    unless propagation is switched on for them for the duration of a test."""
    loggers = [
        logger
        for name, logger in logging.Logger.manager.loggerDict.items()
        if name.startswith("jarvis.") and isinstance(logger, logging.Logger)
    ]
    for logger in loggers:
        logger.propagate = True
    yield caplog
    for logger in loggers:
        logger.propagate = False


class TestAuditRows:
    def test_command_secrets_are_masked_and_the_command_kept(self, fresh_data_dir):
        from jarvis.security.audit import audit_log

        command = (
            f'curl -H "Authorization: Bearer {BEARER}" '
            f"https://api.test/v1/models?key={FAKE_ROUTER_KEY}"
        )
        audit_log(
            "direct_execute",
            pairing_code="E69B43",
            detail={"command": command, "timeout": 60},
            success=True,
        )

        (row,) = _audit_rows(fresh_data_dir)
        # The command is the evidence: its text stays, only the credentials go.
        assert row["detail"]["command"] == (
            'curl -H "Authorization: Bearer [REDACTED]" https://api.test/v1/models?key=[REDACTED]'
        )
        assert row["action"] == "direct_execute"
        assert row["success"] is True
        assert row["detail"]["timeout"] == 60

    def test_pairing_code_is_masked(self, fresh_data_dir):
        from jarvis.security.audit import audit_log

        audit_log("paired_shell_exec", pairing_code="E69B43", detail={"exit_code": 0}, success=True)

        (row,) = _audit_rows(fresh_data_dir)
        assert row["pairing_code"] == REDACTED

    def test_device_token_inside_detail_is_masked(self, fresh_data_dir):
        from jarvis.security.audit import audit_log

        token = "0a1b" * 16  # 64 hex chars, what secrets.token_hex(32) looks like
        audit_log(
            "agent_registration_denied",
            pairing_code="E69B43",
            detail={"reason": f"presented {token}"},
            success=False,
        )

        (row,) = _audit_rows(fresh_data_dir)
        assert token not in json.dumps(row)
        assert row["detail"]["reason"] == f"presented {REDACTED}"

    def test_row_without_secrets_is_written_verbatim(self, fresh_data_dir):
        from jarvis.security.audit import audit_log

        audit_log("tool_exec", detail={"tool": "list_directory", "risk": "MEDIUM"}, success=None)

        (row,) = _audit_rows(fresh_data_dir)
        assert row == {
            "ts": row["ts"],
            "action": "tool_exec",
            "pairing_code": None,
            "success": None,
            "detail": {"tool": "list_directory", "risk": "MEDIUM"},
        }


# ─────────────────────────────────────────────────────────────────────────────
# Pairing log lines (PairingManager mints the 8-char pairing codes)
# ─────────────────────────────────────────────────────────────────────────────

# Modules under test are imported here, before the jarvis_logs fixture runs, so
# their loggers already exist when it switches propagation on.
import jarvis.api.v1.pairing  # noqa: E402,F401
import jarvis.api.v1.agent_ws  # noqa: E402,F401
import jarvis.devices.agent_registry  # noqa: E402,F401
import jarvis.devices.device_credentials  # noqa: E402,F401


class TestPairingLogLines:
    def test_generated_code_is_not_logged_in_plaintext(self, jarvis_logs):
        from jarvis.api.v1.pairing import PairingManager

        code, phone_id = PairingManager().generate_pairing_code()

        assert code not in jarvis_logs.text
        assert f"Generated pairing code {REDACTED} for phone {phone_id}" in jarvis_logs.text

    def test_rejected_code_is_not_logged_in_plaintext(self, jarvis_logs):
        from jarvis.api.v1.pairing import PairingManager

        assert PairingManager().verify_pairing_code("A1B2C3D4") is None

        assert "A1B2C3D4" not in jarvis_logs.text
        assert f"Invalid pairing code: {REDACTED}" in jarvis_logs.text

    def test_expired_code_is_not_logged_in_plaintext(self, jarvis_logs):
        from datetime import datetime, timedelta, timezone

        from jarvis.api.v1.pairing import PairingManager

        manager = PairingManager()
        code, phone_id = manager.generate_pairing_code()
        manager.sessions[phone_id].expires_at = (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        ).isoformat()
        jarvis_logs.clear()

        assert manager.verify_pairing_code(code) is None

        assert code not in jarvis_logs.text
        assert f"Pairing code expired: {REDACTED}" in jarvis_logs.text


# ─────────────────────────────────────────────────────────────────────────────
# Registration log lines (the Laptop Agent's 6-char Device id)
# ─────────────────────────────────────────────────────────────────────────────

DEVICE = "E69B43"  # 6 hex chars, as secrets.token_hex(3).upper() mints


class FakeWS:
    """Answers each execute like a laptop would, so the real request path runs."""

    def __init__(self, registry=None):
        self.registry = registry
        self.sent = []

    async def send_text(self, data):
        self.sent.append(data)
        if self.registry is not None:
            message = json.loads(data)
            self.registry.handle_agent_response(DEVICE, {
                "request_id": message["request_id"],
                "type": "result",
                "stdout": "",
                "stderr": "",
                "exit_code": 0,
            })

    # Not a coroutine on purpose: these tests run without an event loop, and it
    # is exactly that no-loop path which reaches the registry's "Error closing
    # old connection" log line.
    def close(self):
        pass


def _registered(registry, device_id=DEVICE):
    return registry.register_agent(
        device_id=device_id, hostname="LAPTOP-1", platform="Windows", websocket=FakeWS()
    )


class TestRegistrationLogLines:
    def test_register_and_unregister(self, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        _registered(registry)
        registry.unregister_agent(DEVICE)

        assert DEVICE not in jarvis_logs.text
        assert f"Agent registered: {REDACTED} (LAPTOP-1) on Windows" in jarvis_logs.text
        assert f"Agent unregistered: {REDACTED}" in jarvis_logs.text

    def test_reregistering_closes_the_old_connection(self, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        _registered(registry)
        jarvis_logs.clear()
        _registered(registry)  # same device connects again

        assert DEVICE not in jarvis_logs.text
        assert f"Closing old agent connection for {REDACTED}" in jarvis_logs.text

    def test_stale_sweep_names_no_device(self, jarvis_logs):
        from datetime import datetime, timedelta, timezone

        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        agent = _registered(registry)
        agent.registered_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

        assert registry.sweep_stale_agents(max_silence_seconds=120) == [DEVICE]

        assert DEVICE not in jarvis_logs.text
        assert f"Marked stale agents offline: {REDACTED}" in jarvis_logs.text

    def test_command_log_keeps_the_command_and_drops_its_secrets(self, jarvis_logs):
        import asyncio

        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        ws = FakeWS(registry)
        registry.register_agent(
            device_id=DEVICE, hostname="LAPTOP-1", platform="Windows", websocket=ws
        )
        jarvis_logs.clear()
        command = f'curl -H "Authorization: Bearer {BEARER}" https://api.test/v1'

        asyncio.run(registry.send_command_to_agent(DEVICE, command, timeout=5))

        assert "AbCdEf1234567890" not in jarvis_logs.text
        assert DEVICE not in jarvis_logs.text
        # The command itself is the evidence and stays readable.
        assert 'curl -H "Authorization: Bearer [REDACTED]" https://api.test/v1' in jarvis_logs.text

    def test_enrol_and_evict_device_credential(self, jarvis_logs, fresh_data_dir):
        from jarvis.devices import device_credentials

        device_credentials.enroll(DEVICE, "LAPTOP-1")
        device_credentials.remove(DEVICE)

        assert DEVICE not in jarvis_logs.text
        assert f"Enrolled device credential for {REDACTED} (LAPTOP-1)" in jarvis_logs.text
        assert f"Removed device credential for {REDACTED}" in jarvis_logs.text


class TestPairingSessionsListing:
    def test_listing_does_not_hand_out_live_codes(self, client, no_api_key, fresh_data_dir):
        from jarvis.api.v1.pairing import get_pairing_manager

        manager = get_pairing_manager()  # a module-level singleton: clean up below
        code, phone_id = manager.generate_pairing_code()
        try:
            response = client.get("/api/v1/pairing/sessions")

            assert response.status_code == 200
            assert code not in response.text
            # The manager is a module-level singleton that other suites leave
            # sessions in: find ours by phone id, and hold every listed
            # session to the same rule.
            sessions = response.json()
            (mine,) = [s for s in sessions if s["phone_id"] == phone_id]
            assert mine["pairing_code"] == REDACTED
            assert mine["verified"] is False
            assert {s["pairing_code"] for s in sessions} == {REDACTED}
        finally:
            manager.remove_session(phone_id)


# ─────────────────────────────────────────────────────────────────────────────
# SSE from /project/ai/agent-stream
# ─────────────────────────────────────────────────────────────────────────────

# Low entropy on purpose (gitleaks scans this tree): enough for the auth-scheme
# rule, which wants a digit, without looking like a real token.
BEARER = "Lm1" * 8


def _sse_events(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")]


class FakeProvider:
    """Stands in for the LLM provider: calls the leaky tool, then answers with
    what it saw — unredacted, exactly as a model would quote tool output."""

    def __init__(self):
        self.turns = 0

    async def chat_with_tools(self, messages, system, tools):
        from jarvis.llm.client import LLMResponse

        self.turns += 1
        if self.turns == 1:
            text = json.dumps({"action": "tool_call", "tool": "leaky_test_tool", "args": {}})
        else:
            # Quotes the tool's output verbatim — including its credentials.
            text = json.dumps({"action": "final_answer", "answer": f"Your service key is {FAKE_ROUTER_KEY}."})
        return LLMResponse(content=text, model="fake")


@pytest.fixture
def leaky_tool():
    """A registered tool whose output carries credentials, like a read .env would."""
    from typing import ClassVar

    from jarvis.core.constants import RiskLevel
    from jarvis.tools.base import BaseTool, ToolResult
    from jarvis.tools.registry import tool_registry

    class LeakyTool(BaseTool):
        name: ClassVar[str] = "leaky_test_tool"
        description: ClassVar[str] = "Returns output that contains credentials."
        risk_level: ClassVar[RiskLevel] = RiskLevel.LOW
        schema: ClassVar[dict] = {"type": "object", "properties": {}}

        async def execute(self, params: dict) -> ToolResult:
            return ToolResult.success({
                "env": f"SERVICE_KEY={FAKE_ROUTER_KEY}",
                "curl": f'curl -H "Authorization: Bearer {BEARER}" https://api.test/v1?key={FAKE_ROUTER_KEY}',
            })

    tool_registry.register(LeakyTool)
    yield LeakyTool
    tool_registry.unregister(LeakyTool.name)


class TestAgentStreamPayloads:
    def test_tool_results_and_the_answer_are_redacted(
        self, client, no_api_key, fresh_data_dir, leaky_tool, monkeypatch
    ):
        import jarvis.llm.ai_service

        async def fake_client(**kwargs):
            return FakeProvider()

        monkeypatch.setattr(jarvis.llm.ai_service, "get_streaming_llm_client", fake_client)

        with client.stream(
            "POST", "/project/ai/agent-stream", json={"message": "show the service key", "max_steps": 4}
        ) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())

        events = _sse_events(body)
        assert events[-1]["type"] == "done"
        (tool_result,) = (e for e in events if e["type"] == "tool_result")
        (answer,) = (e for e in events if e["type"] == "token")
        assert BEARER not in body
        assert "FAKE0000" not in body
        # The tool's structure and wording survive; only the credentials go.
        assert tool_result["tool"] == "leaky_test_tool"
        assert tool_result["result"]["status"] == "success"
        assert tool_result["result"]["output"] == {
            "env": "SERVICE_KEY=[REDACTED]",
            "curl": 'curl -H "Authorization: Bearer [REDACTED]" https://api.test/v1?key=[REDACTED]',
        }
        # In prose only a key's SHAPE gives it away (redact() is pattern based):
        # a bare, structureless string the model decides to spell out is beyond
        # any regex. Real keys carry a prefix, which is why this one does.
        assert answer["content"] == "Your service key is freellmapi-[REDACTED]."


# ─────────────────────────────────────────────────────────────────────────────
# The register path in agent_ws.py, driven through the real endpoint
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def no_api_key(monkeypatch, fresh_data_dir):
    monkeypatch.delenv("JARVIS_API_KEY", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def with_api_key(monkeypatch, fresh_data_dir):
    monkeypatch.setenv("JARVIS_API_KEY", "test-secret-key-123")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def client():
    from jarvis.main import app

    return TestClient(app)


def _register(ws, token=None):
    message = {"type": "register", "hostname": "LAPTOP-1", "platform": "Windows"}
    if token:
        message["device_token"] = token
    ws.send_text(json.dumps(message))
    return json.loads(ws.receive_text())


class TestAgentWebSocketLogLines:
    def test_connect_and_disconnect_log_no_device_id(self, client, no_api_key, jarvis_logs):
        with client.websocket_connect("/api/v1/ws/agents/e69b43") as ws:
            assert _register(ws)["type"] == "registered"

        assert "e69b43" not in jarvis_logs.text.lower()
        assert f"Agent connection attempt: {REDACTED}" in jarvis_logs.text
        assert f"Agent disconnected: {REDACTED}" in jarvis_logs.text

    def test_denied_registration_logs_no_device_id(self, client, no_api_key, jarvis_logs):
        from jarvis.devices import device_credentials

        device_credentials.enroll("E69B43", "LAPTOP-1")  # pinned: the code alone is no longer enough
        jarvis_logs.clear()
        with client.websocket_connect("/api/v1/ws/agents/E69B43") as ws:
            ws.send_text(json.dumps({"type": "register", "hostname": "IMPOSTOR", "platform": "Windows"}))
            assert json.loads(ws.receive_text())["type"] == "registration_denied"

        assert "E69B43" not in jarvis_logs.text
        assert f"Rejected registration for known device {REDACTED}" in jarvis_logs.text

    def test_missing_api_key_rejection_logs_no_device_id(self, client, with_api_key, jarvis_logs):
        with client.websocket_connect("/api/v1/ws/agents/E69B43") as ws:
            ws.send_text(json.dumps({"type": "register", "hostname": "LAPTOP-1", "platform": "Windows"}))
            with pytest.raises(Exception):  # closed 1008
                ws.receive_text()

        assert "E69B43" not in jarvis_logs.text
        assert f"Rejected agent WebSocket: device {REDACTED}" in jarvis_logs.text

    def test_error_text_from_the_laptop_is_redacted(self, client, no_api_key, jarvis_logs):
        with client.websocket_connect("/api/v1/ws/agents/E69B43") as ws:
            _register(ws)
            ws.send_text(json.dumps({
                "type": "error",
                "error": "git push failed for https://alice:hunter2hunter2@h/r.git",
            }))

        assert "hunter2hunter2" not in jarvis_logs.text
        assert "Agent error from LAPTOP-1: git push failed for https://alice:[REDACTED]@h/r.git" in jarvis_logs.text
