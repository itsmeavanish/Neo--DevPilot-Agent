"""
Protocol handshake (#21): the `register` negotiation between the Backend and
the Laptop Agent — protocol version, declared capabilities, `cwd`, and the
typed errors each side raises when the other is incompatible.

Seams (pre-agreed in the ticket):
  * the WS register handler — a fake agent over the test client
  * the registry's dispatch / capability check
  * the agent's connect/register + back-off — the agent script imported as a
    standalone module (same pattern as TestAgentExecuteEngine)
"""

import asyncio
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from jarvis.config import get_settings

# Shared fixtures (temp data dir, API-key state, test client). Imported rather
# than redefined so every WS suite exercises the same gates.
from tests.test_pairing_security import client, fresh_data_dir, no_api_key  # noqa: F401

AGENT_FILE = Path(__file__).resolve().parents[1] / "agent-installer" / "jarvis_agent.py"

_OMIT = object()


def _register(**overrides) -> dict:
    """A protocol-3 register message from a fake agent."""
    msg = {
        "type": "register",
        "hostname": "TEST-LAPTOP",
        "platform": "Windows",
        "protocol_version": 3,
        "agent_version": "3.0.0",
        "capabilities": ["execute", "file_read", "ping"],
    }
    for key, value in overrides.items():
        if value is _OMIT:
            msg.pop(key, None)
        else:
            msg[key] = value
    return msg


def _denied(ws) -> tuple[dict, WebSocketDisconnect]:
    """Read the denial frame, then the server's close. The type is asserted
    first so a server that accepts instead of denying fails the test instead
    of blocking forever on a close that never comes."""
    resp = json.loads(ws.receive_text())
    assert resp.get("type") == "registration_denied", resp.get("type")
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_text()
    return resp, exc.value


# ─────────────────────────────────────────────────────────────────────────────
# WS register handler: protocol version gate
# ─────────────────────────────────────────────────────────────────────────────


class TestProtocolVersionGate:
    @pytest.mark.parametrize(
        "offered",
        [
            2,        # the agent that is deployed today
            4,        # newer than this Backend
            99,
            "three",  # not a number
            3.5,      # not an integer
            True,     # bool is not a version even though bool < int
            _OMIT,    # pre-negotiation agent: no version at all
        ],
    )
    def test_out_of_range_protocol_is_denied_with_upgrade_instructions(
        self, client, no_api_key, offered
    ):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register(protocol_version=offered)))
            resp, closed = _denied(ws)

        assert resp["type"] == "registration_denied"
        assert resp["reason"] == "unsupported_protocol"
        assert resp["supported"] == [3]
        assert resp["upgrade_url"].startswith("https://")
        assert closed.code == 1008

    def test_denied_agent_is_not_registered(self, client, no_api_key):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register(protocol_version=2)))
            _denied(ws)

        resp = client.get("/api/v1/ws/agents/AA11BB").json()
        assert resp == {"success": False, "error": "Agent not found"}

    def test_denied_handshake_has_no_side_effects(self, client, no_api_key):
        """An old agent must not be enrolled by a handshake that then fails:
        it would never receive the one-time token and would be locked out as
        'device-token-mismatch' once upgraded."""
        from jarvis.devices import device_credentials as dc

        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register(protocol_version=2)))
            _denied(ws)

        assert not dc.known("AA11BB")

    def test_supported_protocol_registers(self, client, no_api_key):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register()))
            resp = json.loads(ws.receive_text())
        assert resp["type"] == "registered"

    @pytest.mark.parametrize(
        "first_frame",
        ['{"type": "hello", "protocol_version": 3}', "[1, 2, 3]", "not json"],
    )
    def test_malformed_register_is_denied_with_a_reason(self, client, no_api_key, first_frame):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(first_frame)
            resp, closed = _denied(ws)
        assert resp["reason"] == "invalid_registration"
        assert closed.code == 1008


# ─────────────────────────────────────────────────────────────────────────────
# WS register handler: declared capabilities
# ─────────────────────────────────────────────────────────────────────────────


class TestDeclaredCapabilities:
    def test_capabilities_are_echoed_in_registered(self, client, no_api_key):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(
                capabilities=["ping", "file_write", "execute", "ping"],
            )))
            resp = json.loads(ws.receive_text())
        assert resp["type"] == "registered"
        assert resp["capabilities"] == ["execute", "file_write", "ping"]
        assert resp["protocol_version"] == 3

    def test_negotiated_details_are_stored_on_the_registered_agent(self, client, no_api_key):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(
                agent_version="3.1.4", capabilities=["ping", "execute"],
            )))
            assert json.loads(ws.receive_text())["type"] == "registered"
            listed = client.get("/api/v1/ws/agents/BB22CC").json()["agent"]
        assert listed["capabilities"] == ["execute", "ping"]
        assert listed["protocol_version"] == 3
        assert listed["agent_version"] == "3.1.4"

    @pytest.mark.parametrize(
        "declared",
        [_OMIT, "ping", {"ping": True}, ["ping", 3], ["ping", "   "]],
    )
    def test_malformed_capabilities_are_denied(self, client, no_api_key, declared):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(capabilities=declared)))
            resp, _ = _denied(ws)
        assert resp["reason"] == "invalid_capabilities"
        assert resp["message"]

    @pytest.mark.parametrize("declared", [[], ["execute", "file_read"]])
    def test_agent_that_cannot_be_pinged_is_denied(self, client, no_api_key, declared):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(capabilities=declared)))
            resp, _ = _denied(ws)
        assert resp["reason"] == "missing_required_capabilities"
        assert resp["missing"] == ["ping"]

    def test_capability_the_backend_cannot_send_is_tolerated(self, client, no_api_key):
        """Capabilities are how a newer agent opts into optional message
        types; a name this Backend does not know is stored, not refused."""
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(capabilities=["ping", "teleport"])))
            resp = json.loads(ws.receive_text())
        assert resp["type"] == "registered"
        assert resp["capabilities"] == ["ping", "teleport"]

    def test_undeclared_type_fails_immediately_with_a_typed_error(self, client, no_api_key):
        """The agent handles ping and execute only. A file write must be
        refused on the Backend — not sent to the laptop to wait out the
        route's 120s timeout."""
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(capabilities=["ping", "execute"])))
            assert json.loads(ws.receive_text())["type"] == "registered"

            started = time.monotonic()
            resp = client.post(
                "/api/v1/ws/agents/BB22CC/fs/write",
                json={"path": "C:/tmp/note.txt", "content": "hi"},
            )
            elapsed = time.monotonic() - started

        assert elapsed < 30, "an undeclared message type must not be dispatched"
        body = resp.json()
        assert body["success"] is False
        assert body["error_type"] == "unsupported_capability"
        assert "file_write" in body["message"]


# ─────────────────────────────────────────────────────────────────────────────
# Registry: dispatch is gated on the declared capabilities
# ─────────────────────────────────────────────────────────────────────────────


class FakeWS:
    def __init__(self):
        self.sent: list[dict] = []
        self.closed = False

    async def send_text(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True


async def _registered(device_id="CAP0001", capabilities=("ping", "file_read")):
    from jarvis.devices.agent_registry import AgentRegistry
    reg = AgentRegistry()
    ws = FakeWS()
    await reg.register_agent(
        device_id=device_id, hostname="H", platform="Windows", websocket=ws,
        protocol_version=3, agent_version="test", capabilities=capabilities,
    )
    return reg, ws


class TestRegistryCapabilityGate:
    async def test_undeclared_request_type_is_refused_without_sending(self):
        reg, ws = await _registered()
        result = await reg.send_agent_request(
            "CAP0001", {"type": "file_write", "path": "x", "content": "y"}, wait_timeout=60
        )
        assert result["success"] is False
        assert result["error_type"] == "unsupported_capability"
        assert result["message_type"] == "file_write"
        assert ws.sent == []

    async def test_declared_request_type_is_dispatched(self):
        reg, ws = await _registered()
        await reg.send_agent_request(
            "CAP0001", {"type": "file_read", "path": "x"}, wait_timeout=0.01
        )
        assert [m["type"] for m in ws.sent] == ["file_read"]
        assert ws.sent[0]["request_id"]
        assert ws.sent[0]["session_token"] == reg.get_agent("CAP0001").session_token

    async def test_execute_is_refused_when_not_declared(self):
        reg, ws = await _registered()
        result = await reg.send_command_to_agent("CAP0001", "echo hi", timeout=5)
        assert result["success"] is False
        assert result["error_type"] == "unsupported_capability"
        assert ws.sent == []

    async def test_execute_stream_is_refused_when_not_declared(self):
        reg, ws = await _registered()
        items = [item async for item in reg.stream_command_from_agent("CAP0001", "echo hi")]
        assert [item["type"] for item in items] == ["end"]
        assert items[0]["success"] is False
        assert items[0]["error_type"] == "unsupported_capability"
        assert ws.sent == []

    async def test_ping_is_refused_when_not_declared(self):
        reg, ws = await _registered(capabilities=("file_read",))
        assert not await reg.ping_agent("CAP0001")
        assert ws.sent == []

    async def test_request_without_a_type_is_refused(self):
        reg, ws = await _registered()
        result = await reg.send_agent_request("CAP0001", {"path": "x"})
        assert result["error_type"] == "invalid_request"
        assert ws.sent == []
