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

import ast
import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from jarvis.config import get_settings

# `fresh_data_dir`, `no_admin_key` and `live_client` come from conftest.py. The
# loader for the Laptop Agent script is shared with the execute-engine suite;
# the signing helpers with the signed-frames suite.
from tests.test_phase1_reliability import load_agent_module  # noqa: F401
from tests.wire import SigningPeer, next_frame as _next_frame  # noqa: F401

AGENT_FILE = Path(__file__).resolve().parents[1] / "agent-installer" / "jarvis_agent.py"

_OMIT = object()


@pytest.fixture()
def client():
    """A plain per-request client — enough for the handshake itself."""
    from jarvis.main import app
    return TestClient(app)


def _register(**overrides) -> dict:
    """A protocol-4 register message from a fake agent."""
    msg = {
        "type": "register",
        "hostname": "TEST-LAPTOP",
        "platform": "Windows",
        "protocol_version": 4,
        "agent_version": "4.0.0",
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
            3,        # the agent deployed before commands named their origin
            2,        # older still
            5,        # newer than this Backend
            99,
            "three",  # not a number
            3.5,      # not an integer
            True,     # bool is not a version even though bool < int
            _OMIT,    # pre-negotiation agent: no version at all
        ],
    )
    def test_out_of_range_protocol_is_denied_with_upgrade_instructions(
        self, client, no_admin_key, offered
    ):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register(protocol_version=offered)))
            resp, closed = _denied(ws)

        assert resp["type"] == "registration_denied"
        assert resp["reason"] == "unsupported_protocol"
        assert resp["supported"] == [4]
        assert resp["upgrade_url"].startswith("https://")
        assert closed.code == 1008

    def test_denied_agent_is_not_registered(self, client, no_admin_key):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register(protocol_version=2)))
            _denied(ws)

        resp = client.get("/api/v1/ws/agents/AA11BB").json()
        assert resp == {"success": False, "error": "Agent not found"}

    def test_denied_handshake_has_no_side_effects(self, client, no_admin_key):
        """An old agent must not be enrolled by a handshake that then fails:
        it would never receive the one-time token and would be locked out as
        'device-token-mismatch' once upgraded."""
        from jarvis.devices import device_credentials as dc

        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register(protocol_version=2)))
            _denied(ws)

        assert not dc.known("AA11BB")

    def test_supported_protocol_registers(self, client, no_admin_key):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register()))
            resp = json.loads(ws.receive_text())
        assert resp["type"] == "registered"

    @pytest.mark.parametrize(
        "first_frame",
        ['{"type": "hello", "protocol_version": 4}', "[1, 2, 3]", "not json"],
    )
    def test_malformed_register_is_denied_with_a_reason(self, client, no_admin_key, first_frame):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(first_frame)
            resp, closed = _denied(ws)
        assert resp["reason"] == "invalid_registration"
        assert closed.code == 1008


# A number with more digits than json.loads accepts (its own 4300-digit limit):
# not a JSONDecodeError, so a narrow `except` lets it slip past the denial.
OVER_LONG_INT = "1" + "0" * 5000
TOO_DEEP = "[" * 200_000


class TestUnreadableFirstFrame:
    """Anything at all can arrive as a first frame. Every unreadable one is
    refused with a typed frame — never a bare close."""

    @pytest.mark.parametrize(
        "frame",
        [
            '{"type": "register", "protocol_version": ' + OVER_LONG_INT + "}",
            TOO_DEEP,
            '{"type": "register", "protocol_version": 4,',
        ],
        ids=["over-long-int", "too-deep", "truncated"],
    )
    def test_an_unparseable_text_frame_is_denied_with_a_typed_frame(
        self, client, no_admin_key, frame
    ):
        with client.websocket_connect("/api/v1/ws/agents/GG77BB") as ws:
            ws.send_text(frame)
            resp, closed = _denied(ws)
        assert resp["reason"] == "invalid_registration"
        assert closed.code == 1008

    def test_a_binary_first_frame_is_denied_with_a_typed_frame(self, client, no_admin_key):
        with client.websocket_connect("/api/v1/ws/agents/GG77BB") as ws:
            ws.send_bytes(b"\x00\x01\x02\xff\xfe")
            resp, closed = _denied(ws)
        assert resp["reason"] == "invalid_registration"
        assert closed.code == 1008

    def test_an_oversized_frame_is_refused_without_being_parsed(self, client, no_admin_key):
        frame = json.dumps({**_register(), "padding": "x" * (32 * 1024)})

        with client.websocket_connect("/api/v1/ws/agents/GG77BB") as ws:
            ws.send_text(frame)
            resp, _ = _denied(ws)

        assert resp["reason"] == "invalid_registration"
        assert "larger than" in resp["message"]


class TestRegisterFieldsAreBounded:
    """Everything in a `register` frame is untrusted and comes back out on the
    wire, in the log and in the audit trail. Oversized fields are refused by
    name and never echoed."""

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("protocol_version", 10 ** 400),
            ("protocol_version", "7" * (1024 * 1024)),
            ("hostname", "h" * 256),
            ("hostname", "h" * (1024 * 1024)),
            ("hostname", {"a": "not", "b": "a", "c": "hostname"}),
            ("agent_version", "9" * 65),
            ("capabilities", ["c"] * 65),
            ("capabilities", ["x" * 65]),
            ("capabilities", ["has space"]),
            ("capabilities", ["-leading-dash"]),
        ],
        ids=[
            "400-digit-version", "1MiB-version", "hostname-256", "hostname-1MiB",
            "hostname-not-a-string", "agent_version-65", "65-capabilities",
            "capability-65-chars", "capability-with-space", "capability-leading-dash",
        ],
    )
    def test_oversized_or_malformed_fields_are_denied_without_being_echoed(
        self, client, no_admin_key, field, value
    ):
        with client.websocket_connect("/api/v1/ws/agents/GG77BB") as ws:
            ws.send_text(json.dumps(_register(**{field: value})))
            resp, _ = _denied(ws)

        assert resp["reason"] in ("invalid_registration", "invalid_capabilities", "unsupported_protocol")
        # The denial message is what goes on the wire, into the log line and
        # into the audit detail — one string, so bounding it here bounds all three.
        assert len(json.dumps(resp)) < 1000

    def test_control_characters_in_identity_fields_are_stripped(self, client, no_admin_key):
        """A newline in a hostname ("a\nb") used to forge a line in the server log."""
        with client.websocket_connect("/api/v1/ws/agents/GG77BB") as ws:
            ws.send_text(json.dumps(_register(
                hostname="LAPTOP\n[INFO] forged line\r\tx", agent_version="3.0.0\n",
            )))
            assert json.loads(ws.receive_text())["type"] == "registered"
            listed = client.get("/api/v1/ws/agents/GG77BB").json()["agent"]

        assert listed["hostname"] == "LAPTOP[INFO] forged linex"
        assert listed["agent_version"] == "3.0.0"

# ─────────────────────────────────────────────────────────────────────────────
# WS register handler: declared capabilities
# ─────────────────────────────────────────────────────────────────────────────


class TestDeclaredCapabilities:
    def test_capabilities_are_echoed_in_registered(self, client, no_admin_key):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(
                capabilities=["ping", "file_write", "execute", "ping"],
            )))
            resp = json.loads(ws.receive_text())
        assert resp["type"] == "registered"
        assert resp["capabilities"] == ["execute", "file_write", "ping"]
        assert resp["protocol_version"] == 4

    def test_negotiated_details_are_stored_on_the_registered_agent(self, client, no_admin_key):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(
                agent_version="3.1.4", capabilities=["ping", "execute"],
            )))
            assert json.loads(ws.receive_text())["type"] == "registered"
            listed = client.get("/api/v1/ws/agents/BB22CC").json()["agent"]
        assert listed["capabilities"] == ["execute", "ping"]
        assert listed["protocol_version"] == 4
        assert listed["agent_version"] == "3.1.4"

    @pytest.mark.parametrize(
        "declared",
        [_OMIT, "ping", {"ping": True}, ["ping", 3], ["ping", "   "]],
    )
    def test_malformed_capabilities_are_denied(self, client, no_admin_key, declared):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(capabilities=declared)))
            resp, _ = _denied(ws)
        assert resp["reason"] == "invalid_capabilities"
        assert resp["message"]

    @pytest.mark.parametrize("declared", [[], ["execute", "file_read"]])
    def test_agent_that_cannot_be_pinged_is_denied(self, client, no_admin_key, declared):
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(capabilities=declared)))
            resp, _ = _denied(ws)
        assert resp["reason"] == "missing_required_capabilities"
        assert resp["missing"] == ["ping"]

    def test_capability_the_backend_cannot_send_is_tolerated(self, client, no_admin_key):
        """Capabilities are how a newer agent opts into optional message
        types; a name this Backend does not know is stored, not refused."""
        with client.websocket_connect("/api/v1/ws/agents/BB22CC") as ws:
            ws.send_text(json.dumps(_register(capabilities=["ping", "teleport"])))
            resp = json.loads(ws.receive_text())
        assert resp["type"] == "registered"
        assert resp["capabilities"] == ["ping", "teleport"]

    def test_undeclared_type_fails_immediately_with_a_typed_error(self, client, no_admin_key):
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
    def __init__(self, close_hangs: bool = False):
        self.sent: list[dict] = []
        self.close_calls = 0
        self.closed = False
        # A half-dead peer never acknowledges a close frame.
        self._close_hangs = close_hangs

    async def send_text(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.close_calls += 1
        if self._close_hangs:
            await asyncio.Event().wait()
        self.closed = True


async def _registered(device_id="CAP0001", capabilities=("ping", "file_read"), close_hangs=False):
    from jarvis.devices.agent_registry import AgentRegistry
    reg = AgentRegistry()
    ws = FakeWS(close_hangs=close_hangs)
    await reg.register_agent(
        device_id=device_id, hostname="H", platform="Windows", websocket=ws,
        protocol_version=4, agent_version="test", capabilities=capabilities,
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

    async def test_execute_results_never_leak_the_internal_offline_marker(self):
        """`_offline` is how send_agent_request flags an unavailable laptop
        to the routes; it never was part of a phone-facing execute result."""
        reg, _ = await _registered("CAP00009", capabilities=("ping", "execute"))
        reg.get_agent("CAP00009").status = "offline"

        result = await reg.send_command_to_agent("CAP00009", "echo hi", timeout=5)

        assert result["error_type"] == "agent_offline"
        assert "_offline" not in result


class TestCommandsHaveOneBuilder:
    """`send_agent_request` is public and takes any payload, so it is also a
    way around the command policy — unless it refuses command frames. Only
    `_command_frame` builds those: it is where every argv is assessed."""

    @pytest.mark.parametrize("message_type", ["execute", "execute_stream"])
    @pytest.mark.parametrize("origin", ["human", "agent", None])
    async def test_a_command_frame_cannot_bypass_the_command_policy(self, message_type, origin):
        reg, ws = await _registered("CAP00012", capabilities=("ping", "execute", "execute_stream"))
        payload = {"type": message_type, "command": "powershell -c whoami"}
        if origin is not None:
            payload["origin"] = origin

        # A short wait: were the frame to go out, this fails in a second
        # instead of after the execute timeout.
        result = await reg.send_agent_request("CAP00012", payload, wait_timeout=1)

        assert result["success"] is False
        assert result["error_type"] == "invalid_request"
        assert ws.sent == []
        assert reg.get_agent("CAP00012").pending_responses == {}

    async def test_a_frame_carrying_both_channels_is_refused_not_guessed(self):
        """argv AND command: no channel wins by silence."""
        reg, _ = await _registered("CAP00013", capabilities=("ping", "execute"))

        frame, refusal = reg._command_frame(
            reg.get_agent("CAP00013"), "execute", argv=["git", "status"], command="whoami",
        )

        assert frame is None
        assert refusal["error_type"] == "invalid_request"
        assert "not both" in refusal["error"]

    async def test_every_other_request_type_still_goes_through(self):
        """The refusal names two types, nothing more."""
        reg, ws = await _registered("CAP00014", capabilities=("ping", "file_read"))
        await reg.send_agent_request("CAP00014", {"type": "file_read", "path": "x"}, wait_timeout=0.01)
        assert [m["type"] for m in ws.sent] == ["file_read"]


# ─────────────────────────────────────────────────────────────────────────────
# `cwd` on execute / execute_stream
# ─────────────────────────────────────────────────────────────────────────────


async def _dispatch_and_answer(reg, ws, device_id: str, awaitable) -> dict:
    """Run a dispatch to the fake agent until its frame is on the wire, answer
    it the way the agent would, and let the dispatch finish. Returns the
    frame the agent received."""
    before = len(ws.sent)
    pending = asyncio.ensure_future(awaitable)
    for _ in range(50):
        await asyncio.sleep(0)
        if len(ws.sent) > before:
            break
    else:
        pending.cancel()
        raise AssertionError("nothing was put on the wire")

    frame = ws.sent[-1]
    reply = {"type": "result", "request_id": frame["request_id"], "success": True, "exit_code": 0}
    if frame["type"] == "execute_stream":
        reply["type"] = "stream_end"
        reg.handle_stream_message(device_id, reply)
    else:
        reg.handle_agent_response(device_id, reply)
    await asyncio.wait_for(pending, timeout=5)
    return frame


class TestCwdOnTheWire:
    async def test_execute_carries_cwd_only_when_given(self):
        reg, ws = await _registered(capabilities=("ping", "execute"))
        with_cwd = await _dispatch_and_answer(
            reg, ws, "CAP0001",
            reg.send_command_to_agent("CAP0001", "echo hi", timeout=5, cwd="C:/work"),
        )
        without = await _dispatch_and_answer(
            reg, ws, "CAP0001",
            reg.send_command_to_agent("CAP0001", "echo hi", timeout=5),
        )
        assert with_cwd["type"] == "execute"
        assert with_cwd["cwd"] == "C:/work"
        # Absent cwd keeps today's wire shape.
        assert "cwd" not in without

    async def test_execute_stream_carries_cwd_only_when_given(self):
        reg, ws = await _registered(capabilities=("ping", "execute_stream"))
        with_cwd = await _dispatch_and_answer(
            reg, ws, "CAP0001",
            reg.stream_command_from_agent("CAP0001", "echo hi", cwd="C:/work").__aiter__().__anext__(),
        )
        without = await _dispatch_and_answer(
            reg, ws, "CAP0001",
            reg.stream_command_from_agent("CAP0001", "echo hi").__aiter__().__anext__(),
        )
        assert with_cwd["type"] == "execute_stream"
        assert with_cwd["cwd"] == "C:/work"
        assert "cwd" not in without

    @pytest.mark.parametrize("cwd", ["", "   ", 42, "C:/work\n", "C:/wo\x00rk"])
    async def test_malformed_cwd_is_refused_before_sending(self, cwd):
        reg, ws = await _registered(capabilities=("ping", "execute", "execute_stream"))
        result = await reg.send_command_to_agent("CAP0001", "echo hi", timeout=5, cwd=cwd)
        assert result["success"] is False
        assert result["error_type"] == "invalid_cwd"
        assert ws.sent == []

    async def test_a_typed_stream_end_from_the_laptop_keeps_its_type(self):
        """The agent answers a bad cwd on execute_stream with one typed
        stream_end; the relay must not strip the type on its way to the phone."""
        reg, ws = await _registered(capabilities=("ping", "execute_stream"))
        stream = reg.stream_command_from_agent("CAP0001", "npm test", cwd="C:/work")
        pending = asyncio.ensure_future(anext(stream))
        await _until_sent(ws)

        reg.handle_stream_message("CAP0001", {
            "type": "stream_end", "request_id": ws.sent[0]["request_id"],
            "success": False, "error_type": "invalid_cwd",
            "error": "Invalid cwd: not an existing directory: C:/work",
            "exit_code": -1, "stderr": "",
        })
        item = await asyncio.wait_for(pending, timeout=5)

        assert item["type"] == "end"
        assert item["error_type"] == "invalid_cwd"
        assert item["error"].startswith("Invalid cwd")

    def test_execute_endpoint_labels_the_command_human_and_keeps_it_as_typed(self, live_client):
        """The same route is the phone's MANUAL TERMINAL (#25): the user's
        line goes as typed, origin "human", with the timeout clamped here."""
        client = live_client
        with client.websocket_connect("/api/v1/ws/agents/CC33EF") as ws:
            ws.send_text(json.dumps(_register(capabilities=["ping", "execute"])))
            peer = SigningPeer(json.loads(ws.receive_text()))  # answers must be signed (#24)

            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(
                    client.post,
                    "/api/v1/ws/agents/CC33EF/execute",
                    json={"command": "cd app && npm run dev", "timeout": 10 ** 12},
                )
                frame = json.loads(_next_frame(pool, ws))
                peer.send(ws, "result", request_id=frame["request_id"],
                          success=True, stdout="dev server up\n", stderr="", exit_code=0)
                resp = pending.result(timeout=15)

        assert frame["type"] == "execute"
        assert frame["origin"] == "human"
        assert frame["command"] == "cd app && npm run dev"
        assert "argv" not in frame
        assert frame["timeout"] == 600
        assert resp.json()["stdout"] == "dev server up\n"

    def test_execute_endpoint_forwards_cwd_to_the_laptop(self, live_client):
        """The human terminal path: the phone's cwd reaches the agent's
        execute frame, and the reply comes back unchanged."""
        client = live_client
        with client.websocket_connect("/api/v1/ws/agents/CC33EE") as ws:
            ws.send_text(json.dumps(_register(capabilities=["ping", "execute"])))
            peer = SigningPeer(json.loads(ws.receive_text()))  # answers must be signed (#24)

            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(
                    client.post,
                    "/api/v1/ws/agents/CC33EE/execute",
                    json={"command": "echo hi", "cwd": "C:/work", "timeout": 5},
                )
                frame = json.loads(_next_frame(pool, ws))
                assert frame["type"] == "execute"
                assert frame["cwd"] == "C:/work"
                peer.send(ws, "result", request_id=frame["request_id"],
                          success=True, stdout="hi\n", stderr="", exit_code=0)
                resp = pending.result(timeout=15)

        assert resp.json()["stdout"] == "hi\n"


class TestCwdIsAbsoluteOrRefused:
    @pytest.mark.parametrize(
        "cwd", ["relative/dir", "./here", "C:drive-relative", "x" * 5000],
    )
    async def test_a_cwd_the_laptop_would_have_to_guess_at_is_refused_here(self, cwd):
        """A relative cwd resolves against wherever the agent was started —
        the autostart task and a manual launch differ — so it is refused
        before it reaches the wire, and its value is not echoed back."""
        reg, ws = await _registered("CAP00010", capabilities=("ping", "execute", "execute_stream"))

        result = await reg.send_command_to_agent("CAP00010", "echo hi", timeout=5, cwd=cwd)
        items = [item async for item in reg.stream_command_from_agent("CAP00010", "echo hi", cwd=cwd)]

        assert result["error_type"] == "invalid_cwd"
        assert items[0]["error_type"] == "invalid_cwd"
        assert ws.sent == []
        assert cwd not in json.dumps([result, items])

    @pytest.mark.parametrize("cwd", ["C:/work", r"\\server\share\dir", "/home/me/work", "~/projects"])
    async def test_an_absolute_cwd_is_sent_as_given(self, cwd):
        reg, ws = await _registered("CAP00011", capabilities=("ping", "execute"))

        frame = await _dispatch_and_answer(
            reg, ws, "CAP00011", reg.send_command_to_agent("CAP00011", "echo hi", timeout=5, cwd=cwd),
        )

        assert frame["cwd"] == cwd

# ─────────────────────────────────────────────────────────────────────────────
# A device re-registers: the old connection's waiters fail now, not later
# ─────────────────────────────────────────────────────────────────────────────


async def _until_sent(ws, count: int = 1) -> None:
    for _ in range(50):
        await asyncio.sleep(0)
        if len(ws.sent) >= count:
            return
    raise AssertionError("nothing was put on the wire")


async def _re_register(reg, device_id: str, **capabilities) -> FakeWS:
    ws = FakeWS()
    await reg.register_agent(
        device_id=device_id, hostname="H-new", platform="Windows", websocket=ws,
        protocol_version=4, agent_version="test", capabilities=capabilities,
    )
    return ws


class TestReregisterFailsOldWaiters:
    async def test_pending_request_fails_at_once_with_a_typed_error(self):
        reg, old_ws = await _registered("RE00001", capabilities=("ping", "file_read"))
        pending = asyncio.ensure_future(
            reg.send_agent_request("RE00001", {"type": "file_read", "path": "x"}, wait_timeout=60)
        )
        await _until_sent(old_ws)  # the laptop has the request; it never answers

        new_ws = await _re_register(reg, "RE00001", ping="ping")
        result = await asyncio.wait_for(pending, timeout=5)

        assert result["success"] is False
        assert result["error_type"] == "agent_replaced"
        assert result["request_id"] == old_ws.sent[0]["request_id"]
        assert reg.get_agent("RE00001").websocket is new_ws
        await _let_background_run()
        assert old_ws.closed is True

    async def test_pending_stream_ends_at_once_with_a_typed_error(self):
        reg, old_ws = await _registered("RE00002", capabilities=("ping", "execute_stream"))
        stream = reg.stream_command_from_agent("RE00002", "npm test")
        pending = asyncio.ensure_future(anext(stream))
        await _until_sent(old_ws)

        await _re_register(reg, "RE00002", ping="ping")
        item = await asyncio.wait_for(pending, timeout=5)

        assert item["type"] == "end"
        assert item["error_type"] == "agent_replaced"
        await _let_background_run()
        assert old_ws.closed is True

    async def test_execute_result_keeps_its_shape_when_superseded(self):
        reg, old_ws = await _registered("RE00003", capabilities=("ping", "execute"))
        pending = asyncio.ensure_future(reg.send_command_to_agent("RE00003", "echo hi", timeout=5))
        await _until_sent(old_ws)
        await _re_register(reg, "RE00003", ping="ping")
        result = await asyncio.wait_for(pending, timeout=5)
        assert result["error_type"] == "agent_replaced"
        assert (result["stdout"], result["stderr"], result["exit_code"]) == ("", "", -1)

    async def test_disconnected_agent_fails_its_pending_waiters_too(self):
        reg, ws = await _registered("RE00004", capabilities=("ping", "file_read", "execute_stream"))
        request = asyncio.ensure_future(
            reg.send_agent_request("RE00004", {"type": "file_read", "path": "x"}, wait_timeout=60)
        )
        stream = asyncio.ensure_future(anext(reg.stream_command_from_agent("RE00004", "npm test")))
        await _until_sent(ws, count=2)

        reg.unregister_agent("RE00004")
        request_result = await asyncio.wait_for(request, timeout=5)
        stream_item = await asyncio.wait_for(stream, timeout=5)

        assert request_result["error_type"] == "agent_disconnected"
        assert stream_item["type"] == "end"
        assert stream_item["error_type"] == "agent_disconnected"

    def test_phone_request_waiting_on_the_old_session_fails_at_once(self, live_client):
        """The same device reconnects (laptop woke up, agent restarted) while
        the phone is waiting on a read: the phone gets its answer now."""
        client = live_client
        with client.websocket_connect("/api/v1/ws/agents/DD44GG") as old:
            old.send_text(json.dumps(_register(capabilities=["ping", "file_read"])))
            first = json.loads(old.receive_text())
            assert first["type"] == "registered"

            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(
                    client.post,
                    "/api/v1/ws/agents/DD44GG/fs/read",
                    json={"path": "C:/notes.txt"},
                )
                frame = json.loads(_next_frame(pool, old))
                assert frame["type"] == "file_read"

                # Same device, back with the token it was issued.
                with client.websocket_connect("/api/v1/ws/agents/DD44GG") as new:
                    new.send_text(json.dumps(_register(
                        capabilities=["ping"], device_token=first["device_token"],
                    )))
                    assert json.loads(_next_frame(pool, new))["type"] == "registered"
                    # The superseded socket is closed by the server.
                    with pytest.raises(WebSocketDisconnect):
                        _next_frame(pool, old)
                resp = pending.result(timeout=15)

        body = resp.json()
        assert body["error_type"] == "agent_replaced"
        assert body["content"] == ""


async def _let_background_run() -> None:
    """Give work the registry scheduled (closing superseded sockets) a few
    loop turns."""
    for _ in range(20):
        await asyncio.sleep(0)


class TestReregisterNeverStalls:
    async def test_registration_does_not_wait_for_the_old_peers_close(self):
        """A half-dead connection never acks a close frame. The live reconnect
        must not sit behind that handshake — it once took 10 s and three
        attempts — and the old socket must still be closed, exactly once."""
        reg, old_ws = await _registered("RE00006", close_hangs=True)

        new_ws = await asyncio.wait_for(_re_register(reg, "RE00006", ping="ping"), timeout=1)

        assert reg.get_agent("RE00006").websocket is new_ws
        await _let_background_run()
        assert old_ws.close_calls == 1

    async def test_waiters_are_settled_though_the_close_never_completes(self):
        reg, old_ws = await _registered(
            "RE00007", capabilities=("ping", "file_read", "execute_stream"), close_hangs=True,
        )
        request = asyncio.ensure_future(
            reg.send_agent_request("RE00007", {"type": "file_read", "path": "x"}, wait_timeout=60)
        )
        stream = asyncio.ensure_future(anext(reg.stream_command_from_agent("RE00007", "npm test")))
        await _until_sent(old_ws, count=2)

        await asyncio.wait_for(_re_register(reg, "RE00007", ping="ping"), timeout=1)

        assert (await asyncio.wait_for(request, timeout=5))["error_type"] == "agent_replaced"
        stream_item = await asyncio.wait_for(stream, timeout=5)
        assert stream_item["type"] == "end"
        assert stream_item["error_type"] == "agent_replaced"

    async def test_a_request_raised_mid_registration_reaches_the_new_agent(self):
        """Whatever the interleaving, a request is answered by the new agent
        or settled as superseded — never parked on the abandoned one."""
        reg, old_ws = await _registered(
            "RE00008", capabilities=("ping", "file_read"), close_hangs=True,
        )
        new_ws = FakeWS(close_hangs=True)
        frames_on_old_socket = len(old_ws.sent)

        registration = asyncio.ensure_future(reg.register_agent(
            device_id="RE00008", hostname="H-new", platform="Windows", websocket=new_ws,
            protocol_version=4, agent_version="test", capabilities=("ping", "file_read"),
        ))
        request = asyncio.ensure_future(
            reg.send_agent_request("RE00008", {"type": "file_read", "path": "x"}, wait_timeout=60)
        )
        await asyncio.wait_for(registration, timeout=1)
        for _ in range(50):
            await asyncio.sleep(0)
            if new_ws.sent:
                break

        # It went to the new socket — the old one saw nothing new — and is answered there.
        assert [m["type"] for m in new_ws.sent] == ["file_read"]
        assert len(old_ws.sent) == frames_on_old_socket
        reg.handle_agent_response("RE00008", {
            "type": "file_content", "request_id": new_ws.sent[0]["request_id"],
            "success": True, "content": "ok",
        })
        assert (await asyncio.wait_for(request, timeout=5))["content"] == "ok"

    async def test_two_registrations_in_flight_leave_the_registry_on_the_live_one(self):
        reg, first = await _registered("RE00009", capabilities=("ping",), close_hangs=True)
        second, third = FakeWS(close_hangs=True), FakeWS(close_hangs=True)

        def registration(ws):
            return reg.register_agent(
                device_id="RE00009", hostname="H", platform="Windows", websocket=ws,
                protocol_version=4, agent_version="test", capabilities=("ping",),
            )

        await asyncio.wait_for(
            asyncio.gather(registration(second), registration(third)), timeout=1
        )
        await _let_background_run()

        # Last one in is live; every socket it superseded is closed exactly once.
        assert reg.get_agent("RE00009").websocket is third
        assert (first.close_calls, second.close_calls, third.close_calls) == (1, 1, 0)

    def test_a_failed_registration_never_strands_a_fresh_token(
        self, client, no_admin_key, monkeypatch
    ):
        """The device token is shown exactly once, in the `registered` frame.
        If the registration dies after the token is issued but before that
        frame goes out, the enrollment is rolled back — otherwise the laptop
        would be locked out as device-token-mismatch for good."""
        from jarvis.devices import device_credentials as dc
        from jarvis.devices.agent_registry import AgentRegistry

        async def registry_down(self, *args, **kwargs):
            raise RuntimeError("registry unavailable")

        monkeypatch.setattr(AgentRegistry, "register_agent", registry_down)

        with client.websocket_connect("/api/v1/ws/agents/FF66AA") as ws:
            ws.send_text(json.dumps(_register()))
            with pytest.raises(WebSocketDisconnect):  # no `registered` frame delivered
                ws.receive_text()

        assert not dc.known("FF66AA")


# ─────────────────────────────────────────────────────────────────────────────
# The suite against the real app
# ─────────────────────────────────────────────────────────────────────────────


class TestRateLimitBudgetIsPerTest:
    def test_a_test_starts_with_an_untouched_budget(self):
        """Every TestClient request comes from one IP (`testclient`), and the
        limiter is a process-global 60-a-minute bucket: without the reset in
        conftest, the 61st HTTP request anywhere in a session is refused with
        429 — whichever test happens to send it. (That was the phone test in
        TestReregisterFailsOldWaiters, once main carried enough HTTP tests to
        spend the budget first.) Meaningful in a full-suite run, where the
        files before this one have made requests; vacuous when run alone."""
        from jarvis.api.middleware.security import get_rate_limiter

        limiter = get_rate_limiter()
        assert sum(len(stamps) for stamps in limiter.minute_requests.values()) == 0
        assert sum(len(stamps) for stamps in limiter.hour_requests.values()) == 0


# ─────────────────────────────────────────────────────────────────────────────
# Laptop Agent: `cwd`
# ─────────────────────────────────────────────────────────────────────────────

# Every message type a protocol-4 Laptop Agent handles. Mirrors the agent's
# own dispatch table; test_real_agent_handshake... keeps it in step.
ALL_CAPABILITIES = sorted([
    "ping", "execute", "execute_stream", "directory_list", "project_info",
    "file_read", "file_write", "file_search", "telemetry_request",
])

# The session secret the fake server issues at `registered`. Every frame it
# sends the agent afterwards is signed with it (#24) — `agent.server` signs.
SESSION_SECRET = "test-session-secret"


def _bare_agent(mod):
    """An agent with no socket: `_send` is captured instead of written."""
    agent = mod.JarvisAgent.__new__(mod.JarvisAgent)
    agent.hmac_secret = None
    agent.ws = None
    agent._send_lock = asyncio.Lock()
    agent._open_session(SESSION_SECRET)  # the transport state a real connect() sets up
    agent.server = SigningPeer({"hmac_secret": SESSION_SECRET})
    sent: list[dict] = []

    async def capture(payload):
        sent.append(payload)

    agent._send = capture
    return agent, sent


def _print_file(filename: str, mod) -> str:
    """A command that prints `filename` from the current directory."""
    return f"type {filename}" if mod.platform.system() == "Windows" else f"cat {filename}"


def _terminal(mod) -> None:
    """Grant the manual terminal on this laptop (the tests below type into it)."""
    assert mod.main(["--grant", "manual_terminal"]) == 0


def _human(command: str, cwd=None, timeout: int = 20) -> dict:
    """An execute frame the way the phone's manual terminal sends one."""
    frame = {"origin": "human", "command": command, "timeout": timeout}
    if cwd is not None:
        frame["cwd"] = str(cwd)
    return frame


class TestAgentHonoursCwd:
    def test_execute_runs_in_the_given_directory(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, _ = _bare_agent(mod)
        _terminal(mod)
        work = tmp_path / "somewhere" / "nested"
        work.mkdir(parents=True)
        (work / "marker.txt").write_text("made-it")
        assert mod.main(["--allow", str(work)]) == 0

        result = asyncio.run(agent.execute(_human(_print_file("marker.txt", mod), cwd=work)))

        assert result["success"] is True, result
        assert "made-it" in result["stdout"]

    def test_execute_without_cwd_keeps_the_agent_directory(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, _ = _bare_agent(mod)
        _terminal(mod)
        (tmp_path / "marker.txt").write_text("home-base")
        monkeypatch.chdir(tmp_path)

        result = asyncio.run(agent.execute(_human(_print_file("marker.txt", mod))))

        assert result["success"] is True, result
        assert "home-base" in result["stdout"]

    @pytest.mark.parametrize("cwd_is", ["missing", "a_file"])
    def test_execute_with_invalid_cwd_is_a_typed_error(self, tmp_path, monkeypatch, cwd_is):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, _ = _bare_agent(mod)
        _terminal(mod)
        assert mod.main(["--allow", str(tmp_path)]) == 0
        (tmp_path / "plain.txt").write_text("not a directory")
        cwd = str(tmp_path / "no-such-dir") if cwd_is == "missing" else str(tmp_path / "plain.txt")

        result = asyncio.run(agent.execute(_human("echo hi", cwd=cwd)))

        assert result["success"] is False
        assert result["error_type"] == "invalid_cwd"
        assert result["exit_code"] == -1
        assert result["stdout"] == ""

    def test_execute_stream_runs_in_the_given_directory(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, sent = _bare_agent(mod)
        _terminal(mod)
        work = tmp_path / "stream-here"
        work.mkdir()
        (work / "marker.txt").write_text("made-it")
        assert mod.main(["--allow", str(work)]) == 0

        asyncio.run(agent.execute_stream(_human(_print_file("marker.txt", mod), cwd=work), request_id="r9"))

        assert [m["data"] for m in sent if m["type"] == "stream_chunk"] == ["made-it"]
        assert sent[-1]["type"] == "stream_end" and sent[-1]["success"] is True

    def test_execute_stream_with_invalid_cwd_is_one_typed_error(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, sent = _bare_agent(mod)
        _terminal(mod)
        assert mod.main(["--allow", str(tmp_path)]) == 0

        asyncio.run(agent.execute_stream(
            _human("echo hi", cwd=tmp_path / "no-such-dir"), request_id="r10",
        ))

        assert [m["type"] for m in sent] == ["stream_end"]
        assert sent[0]["error_type"] == "invalid_cwd"
        assert sent[0]["success"] is False

    async def test_every_execute_message_carries_its_cwd_to_the_runner(self, tmp_path, monkeypatch):
        """handle_message must hand the cwd to both runners; a cwd that is
        wrong on purpose makes a dropped cwd show up as an unexpected success."""
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, sent = _bare_agent(mod)
        _terminal(mod)
        assert mod.main(["--allow", str(tmp_path)]) == 0
        bad_cwd = str(tmp_path / "no-such-dir")

        # Signed, as the server sends it; one request id each, as the server
        # mints them — a repeated id is a duplicate the agent answers from its
        # ledger instead of running.
        for n, msg_type in enumerate(("execute", "execute_stream")):
            await agent.handle_message(json.dumps(agent.server.frame(
                msg_type, **_human("echo hi", cwd=bad_cwd), request_id=f"r11-{n}",
            )))

        assert [(m["type"], m.get("error_type")) for m in sent] == [
            ("result", "invalid_cwd"),
            ("stream_end", "invalid_cwd"),
        ]


# ─────────────────────────────────────────────────────────────────────────────
# Laptop Agent: speaks protocol 4
# ─────────────────────────────────────────────────────────────────────────────

_PROTOCOL_DENIED = {
    "type": "registration_denied",
    "reason": "unsupported_protocol",
    "supported": [4],
    "upgrade_url": "https://example.invalid/upgrade",
    "message": "This server speaks protocol 4 but the agent offered 3.",
}


class FakeSocket:
    """Stands in for the `websockets` connection: scripted server replies."""

    def __init__(self, replies):
        self._replies = list(replies)
        self.sent: list[dict] = []

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        return self._replies.pop(0)

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


def _agent_with_replies(mod, monkeypatch, replies, connect_log=None):
    """A real agent whose server is a FakeSocket answering `replies` (one
    JSON frame per connect). A `registered` reply carries `SESSION_SECRET`,
    as the real server's does; `agent.server` signs frames with it."""
    batches = [
        [{**r, "hmac_secret": SESSION_SECRET} if r.get("type") == "registered" else r for r in batch]
        for batch in replies
    ]

    async def fake_connect(url, **kwargs):
        if connect_log is not None:
            connect_log.append(url)
        return FakeSocket([json.dumps(r) for r in batches.pop(0)])

    monkeypatch.setattr(mod.websockets, "connect", fake_connect)
    agent = mod.JarvisAgent()
    agent.server = SigningPeer({"hmac_secret": SESSION_SECRET})
    return agent


class TestAgentSpeaksProtocol4:
    def test_real_agent_handshake_is_accepted_by_the_backend(self, client, no_admin_key, tmp_path, monkeypatch):
        """The one test that keeps both sides honest: the register frame the
        real agent builds is fed to the real server handler."""
        from jarvis.devices import protocol
        mod = load_agent_module(tmp_path, monkeypatch)
        agent = _agent_with_replies(mod, monkeypatch, [[{"type": "registered", "message": "ok"}]])

        assert asyncio.run(agent.connect()) is True
        register = agent.ws.sent[0]
        assert register["type"] == "register"

        with client.websocket_connect(f"/api/v1/ws/agents/{mod.PAIRING_CODE}") as ws:
            ws.send_text(json.dumps(register))
            resp = json.loads(ws.receive_text())

        assert resp["type"] == "registered"
        assert resp["protocol_version"] == 4
        assert resp["capabilities"] == sorted(register["capabilities"])
        assert resp["capabilities"] == ALL_CAPABILITIES
        assert protocol.REQUIRED_CAPABILITIES <= set(register["capabilities"])
        assert set(register["capabilities"]) <= protocol.REQUEST_TYPES
        assert register["agent_version"]

    async def test_agent_refuses_only_what_it_did_not_declare(self, tmp_path, monkeypatch):
        """Capabilities are enforced on the laptop too: every declared type
        gets a real answer, a type it never declared gets a typed refusal."""
        mod = load_agent_module(tmp_path, monkeypatch)
        agent = _agent_with_replies(mod, monkeypatch, [[{"type": "registered", "message": "ok"}]])
        assert await agent.connect() is True

        async def ask(msg_type):
            agent.ws.sent.clear()
            await agent.handle_message(json.dumps(
                agent.server.frame(msg_type, request_id=f"r-{msg_type}")
            ))
            return agent.ws.sent

        for declared in ALL_CAPABILITIES:
            replies = await ask(declared)
            assert replies, f"{declared}: no answer at all"
            assert "unsupported_capability" not in [r.get("error_type") for r in replies], declared

        (refusal,) = await ask("teleport")
        assert refusal["type"] == "error"
        assert refusal["error_type"] == "unsupported_capability"
        assert "teleport" in refusal["error"]

    def test_unsupported_protocol_is_surfaced_with_the_upgrade_instructions(self, tmp_path, monkeypatch, capsys):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent = _agent_with_replies(mod, monkeypatch, [[_PROTOCOL_DENIED]])

        assert asyncio.run(agent.connect()) is False

        out = capsys.readouterr().out
        assert "unsupported_protocol" in out
        assert "https://example.invalid/upgrade" in out
        assert "[4]" in out

    async def test_run_stops_retrying_after_an_unsupported_protocol_denial(self, tmp_path, monkeypatch, capsys):
        mod = load_agent_module(tmp_path, monkeypatch)
        attempts: list = []
        agent = _agent_with_replies(
            mod, monkeypatch, [[_PROTOCOL_DENIED]] * 50, connect_log=attempts,
        )
        # A retry that waits would never be seen: every sleep returns at once,
        # so a loop that keeps retrying spins fast and shows up in `attempts`.
        delays: list = []
        real_sleep = asyncio.sleep

        async def instant_sleep(delay):
            delays.append(delay)
            await real_sleep(0)

        monkeypatch.setattr(mod, "_pause", instant_sleep)

        run = asyncio.ensure_future(agent.run())
        try:
            for _ in range(100):
                await real_sleep(0.01)
        finally:
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run

        assert attempts and all(url.endswith(mod.PAIRING_CODE) for url in attempts)
        assert len(attempts) == 1, "an unsupported agent must not keep knocking"
        assert "https://example.invalid/upgrade" in capsys.readouterr().out

    async def test_token_mismatch_is_still_retried_after_a_cooldown(self, tmp_path, monkeypatch, capsys):
        """A pinned-code denial can be fixed server-side, so — unlike an
        unsupported protocol — it is retried, on the long cool-down."""
        mod = load_agent_module(tmp_path, monkeypatch)
        attempts: list = []
        agent = _agent_with_replies(
            mod, monkeypatch,
            [[{"type": "registration_denied", "reason": "device-token-mismatch"}]]
            + [[{"type": "registered", "message": "ok", "session_token": "sess"}]] * 50,
            connect_log=attempts,
        )
        delays: list = []
        real_sleep = asyncio.sleep

        async def instant_sleep(delay):
            delays.append(delay)
            await real_sleep(0)

        monkeypatch.setattr(mod, "_pause", instant_sleep)

        run = asyncio.ensure_future(agent.run())
        try:
            for _ in range(200):
                await real_sleep(0.01)
                if len(attempts) >= 2:
                    break
        finally:
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run

        assert delays[0] == 300.0
        # The retry went through: a session was opened.
        assert agent.hmac_secret == SESSION_SECRET


# Every `error_type` the Laptop Agent may put on a failure frame. Pinned here
# so the vocabulary stays small and the names stay put; the server forwards
# them to the phone unchanged.
AGENT_ERROR_TYPES = {
    "invalid_request", "not_found", "not_a_directory", "permission_denied",
    "too_large", "io_error", "failed", "invalid_cwd", "rejected_command",
    "timeout", "spawn_failed", "unauthorized", "unsupported_capability",
    "workspace_not_approved", "grant_required",  # the laptop's own refusals (#25)
    "protected_path",  # git's own directory inside an approved root (#25, #57)
    "clock_skew", "duplicate",  # with signed, sequenced frames (#24)
}


class TestCwdIsJudgedTotally:
    @pytest.mark.parametrize(
        "cwd", ["~no-such-user-zz9", "relative/dir", "./here"], ids=["unknown-home", "relative", "dot-relative"],
    )
    def test_an_unusable_cwd_is_answered_on_both_runners(self, tmp_path, monkeypatch, cwd):
        """`~nobody` makes expanduser() raise RuntimeError (it escaped
        `_InvalidCwd`, so nothing was sent and the server waited out the
        timeout). A relative cwd would run against wherever the agent happened
        to be started from — the autostart task and a manual launch differ."""
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, sent = _bare_agent(mod)
        _terminal(mod)

        result = asyncio.run(agent.execute(_human("echo hi", cwd=cwd)))
        assert result["error_type"] == "invalid_cwd"

        sent.clear()
        asyncio.run(agent.execute_stream(_human("echo hi", cwd=cwd), request_id="r12"))
        assert [(m["type"], m.get("error_type")) for m in sent] == [("stream_end", "invalid_cwd")]

    @pytest.mark.parametrize(
        ("raised", "expected"),
        [
            (PermissionError("denied"), "spawn_failed"),
            (OSError("WinError 5"), "spawn_failed"),
            (FileNotFoundError("gone"), "invalid_cwd"),
            (NotADirectoryError("not a directory"), "invalid_cwd"),
        ],
    )
    def test_a_spawn_failure_is_blamed_on_the_cwd_only_when_it_is_the_cwd(
        self, tmp_path, monkeypatch, raised, expected
    ):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, _ = _bare_agent(mod)
        _terminal(mod)
        assert mod.main(["--allow", str(tmp_path)]) == 0

        async def cannot_spawn(*args, **kwargs):
            raise raised

        # The process boundary: the directory passed the check, the OS refused at spawn.
        monkeypatch.setattr(mod.asyncio, "create_subprocess_shell", cannot_spawn)

        with_cwd = asyncio.run(agent.execute(_human("echo hi", cwd=tmp_path, timeout=5)))
        without_cwd = asyncio.run(agent.execute(_human("echo hi", timeout=5)))

        assert with_cwd["error_type"] == expected
        assert without_cwd["error_type"] == "spawn_failed"


class TestAgentFailuresAreTyped:
    def test_the_vocabulary_is_exactly_the_pinned_one(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        declared = {name[4:].lower() for name in vars(mod) if name.startswith("ERR_")}
        assert declared == AGENT_ERROR_TYPES

    async def test_every_file_failure_answers_with_a_known_error_type(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent, sent = _bare_agent(mod)
        assert mod.main(["--allow", str(tmp_path)]) == 0
        (tmp_path / "plain.txt").write_text("x")
        too_big = tmp_path / "big.bin"
        too_big.write_bytes(b"\0" * (5 * 1024 * 1024 + 1))
        # What the old write block-list refused by name: root containment
        # refuses it like any other path outside every approved root.
        outside = "C:\\Windows\\system32\\x.txt" if mod.platform.system() == "Windows" else "/etc/x"

        cases = [
            ({"type": "directory_list", "path": str(tmp_path / "missing")}, "directory_listing", "not_found"),
            ({"type": "directory_list", "path": str(tmp_path / "plain.txt")}, "directory_listing", "not_a_directory"),
            ({"type": "file_read", "path": str(tmp_path / "missing.txt")}, "file_content", "not_found"),
            ({"type": "file_read", "path": str(too_big)}, "file_content", "too_large"),
            ({"type": "file_write", "path": "x.txt"}, "file_result", "invalid_request"),
            ({"type": "file_write", "path": outside, "content": "x"}, "file_result", "workspace_not_approved"),
            ({"type": "project_info", "path": str(tmp_path / "missing")}, "project_info_result", "not_found"),
            ({"type": "project_info", "path": str(tmp_path / "plain.txt")}, "project_info_result", "not_a_directory"),
            ({"type": "file_search", "query": "  "}, "search_result", "invalid_request"),
            ({"type": "file_search", "query": "x", "path": str(tmp_path / "missing")}, "search_result", "not_found"),
        ]

        for n, (message, reply_type, error_type) in enumerate(cases):
            sent.clear()
            # Signed, as the server sends it; one request id each — a
            # repeated id is a duplicate, answered from the ledger.
            await agent.handle_message(json.dumps(
                agent.server.frame(request_id=f"r{n}", **message)
            ))
            assert len(sent) == 1, message
            assert (sent[0]["type"], sent[0]["success"]) == (reply_type, False), message
            assert sent[0]["error_type"] == error_type, message
            assert sent[0]["error_type"] in AGENT_ERROR_TYPES

    def test_no_failure_frame_is_built_by_hand(self):
        """A failure frame with no `error_type` reaches the phone as
        `error_type: None`. Every failure goes through the typed constructors,
        so no literal in the agent says `"success": False` on its own."""
        tree = ast.parse(AGENT_FILE.read_text(encoding="utf-8"))
        constructors = {"_failure", "_reply_failure"}  # the two places that may say it
        tree.body = [
            node for node in tree.body
            if not (isinstance(node, ast.FunctionDef) and node.name in constructors)
        ]
        hand_built = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Dict)
            and any(
                isinstance(key, ast.Constant) and key.value == "success"
                and isinstance(value, ast.Constant) and value.value is False
                for key, value in zip(node.keys, node.values)
            )
        ]
        assert hand_built == []

# ─────────────────────────────────────────────────────────────────────────────
# Dead message types are gone from both sides
# (`status_request` had no sender, `status` no server handler, and
#  `command_response` was never sent by an agent)
# ─────────────────────────────────────────────────────────────────────────────


def _ask(agent, msg_type: str, **fields) -> list:
    """Send one message to a connected agent as the server would — signed,
    with the next sequence number — and return everything it sent back."""
    agent.ws.sent.clear()
    asyncio.run(agent.handle_message(json.dumps(
        agent.server.frame(msg_type, request_id=f"r-{msg_type}", **fields)
    )))
    return agent.ws.sent


class TestDeadMessageTypesAreGone:
    def test_removed_types_are_out_of_the_protocol_vocabulary(self):
        from jarvis.devices import protocol
        assert "status_request" not in protocol.REQUEST_TYPES
        assert not {"status", "command_response"} & protocol.RESPONSE_TYPES

    def test_status_request_is_refused_by_the_agent(self, tmp_path, monkeypatch):
        mod = load_agent_module(tmp_path, monkeypatch)
        agent = _agent_with_replies(mod, monkeypatch, [[{"type": "registered", "message": "ok"}]])
        assert asyncio.run(agent.connect()) is True

        replies = _ask(agent, "status_request")

        assert [r["type"] for r in replies] == ["error"]
        assert replies[0]["error_type"] == "unsupported_capability"

    @pytest.mark.parametrize("dead_type", ["command_response", "status"])
    def test_a_removed_agent_message_cannot_answer_a_request(self, live_client, dead_type):
        """`command_response` used to be accepted as a reply. The request must
        only ever be answered by a frame that is still in the protocol."""
        client = live_client
        with client.websocket_connect("/api/v1/ws/agents/EE55HH") as ws:
            ws.send_text(json.dumps(_register(capabilities=["ping", "execute"])))
            peer = SigningPeer(json.loads(ws.receive_text()))  # answers must be signed (#24)

            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(
                    client.post,
                    "/api/v1/ws/agents/EE55HH/execute",
                    json={"command": "echo hi", "timeout": 5},
                )
                frame = json.loads(_next_frame(pool, ws))
                assert frame["type"] == "execute"
                # First the removed type posing as the answer, then the real one.
                # Both genuine: the type is what keeps the first from answering.
                peer.send(ws, dead_type, request_id=frame["request_id"],
                          success=True, stdout="spoofed", stderr="", exit_code=0)
                peer.send(ws, "result", request_id=frame["request_id"],
                          success=True, stdout="real", stderr="", exit_code=0)
                resp = pending.result(timeout=15)

        assert resp.json()["stdout"] == "real"

