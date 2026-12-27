"""
The Backend's half of #25: what it puts on the wire for the two command
channels, and what it refuses to put there at all.

  agent channel   — an allow-listed argv + origin "agent" (never a shell
                    string): the LLM tool (`run_paired_command`) and every
                    server-authored sender
  manual terminal — the phone user's own line + origin "human", typo-guarded

The registry is real; only the laptop's end of the WebSocket is faked, and
every test asserts the complete frame the laptop receives.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from jarvis.devices import protocol
from jarvis.devices.agent_registry import AgentRegistry
from jarvis.execution_context import clear_pairing_context, set_pairing_context

DEVICE_ID = "CHAN0001"


class FakeWS:
    """The laptop's end of the socket: records every frame it receives."""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        pass


async def _registered(device_id=DEVICE_ID, platform="Windows",
                      capabilities=("ping", "execute", "execute_stream")):
    reg = AgentRegistry()
    ws = FakeWS()
    await reg.register_agent(
        device_id=device_id, hostname="LAPTOP", platform=platform, websocket=ws,
        protocol_version=protocol.PROTOCOL_VERSION, agent_version="test", capabilities=capabilities,
    )
    return reg, ws


async def _dispatch_and_answer(reg, ws, awaitable, device_id=DEVICE_ID):
    """Run a dispatch until its frame is on the wire, answer it the way the
    laptop would, and let the dispatch finish. Returns (frame, result)."""
    frame, pending = await _first_frame(ws, awaitable)
    reg.handle_agent_response(device_id, {
        "type": "result", "request_id": frame["request_id"], "success": True,
        "stdout": "ok", "stderr": "", "exit_code": 0,
    })
    return frame, await asyncio.wait_for(pending, timeout=5)


async def _first_frame(ws, awaitable) -> tuple[dict, object]:
    """Start a dispatch and return its first frame with the pending task."""
    before = len(ws.sent)
    pending = asyncio.ensure_future(awaitable)
    for _ in range(50):
        await asyncio.sleep(0)
        if len(ws.sent) > before:
            return ws.sent[-1], pending
    pending.cancel()
    raise AssertionError("nothing was put on the wire")


# ─────────────────────────────────────────────────────────────────────────────
# What goes on the wire
# ─────────────────────────────────────────────────────────────────────────────


class TestAgentChannelFrames:
    async def test_argv_goes_as_argv_with_its_origin_and_cwd(self):
        reg, ws = await _registered()
        frame, result = await _dispatch_and_answer(
            reg, ws, reg.send_argv_to_agent(DEVICE_ID, ["git", "status", "-sb"], cwd="C:/work", timeout=20),
        )
        assert frame["type"] == "execute"
        assert frame["argv"] == ["git", "status", "-sb"]
        assert frame["origin"] == "agent"
        assert frame["cwd"] == "C:/work"
        assert frame["timeout"] == 20
        assert "command" not in frame
        assert result["stdout"] == "ok"

    async def test_stdin_travels_as_its_own_field(self):
        reg, ws = await _registered()
        frame, _ = await _dispatch_and_answer(
            reg, ws,
            reg.send_argv_to_agent(DEVICE_ID, ["gh", "api", "x", "--input", "-"], cwd="C:/w", stdin='{"a": "b & c"}'),
        )
        assert frame["stdin"] == '{"a": "b & c"}'

    async def test_nothing_is_sent_without_a_cwd(self):
        """An agent-channel command always runs inside an approved root, and
        only the laptop knows them: the Backend sends the command without a
        cwd and the laptop's typed refusal comes back."""
        reg, ws = await _registered()
        frame, _ = await _dispatch_and_answer(reg, ws, reg.send_argv_to_agent(DEVICE_ID, ["git", "status"]))
        assert "cwd" not in frame

    async def test_an_argv_the_policy_refuses_never_reaches_the_wire(self):
        reg, ws = await _registered()
        for argv in (["powershell", "-File", "x.ps1"], ["git", "status", "&", "whoami"], ["format", "D:"]):
            result = await reg.send_argv_to_agent(DEVICE_ID, argv, cwd="C:/work")
            assert result["success"] is False
            assert result["error_type"] == "rejected_command", argv
            assert (result["stdout"], result["stderr"], result["exit_code"]) == ("", "", -1)
        assert ws.sent == []

    async def test_a_posix_laptop_is_judged_with_posix_rules(self):
        reg, ws = await _registered(platform="Linux")
        refused = await reg.send_argv_to_agent(DEVICE_ID, ["echo", "$(whoami)"], cwd="/w")
        assert refused["error_type"] == "rejected_command"
        frame, _ = await _dispatch_and_answer(
            reg, ws, reg.send_argv_to_agent(DEVICE_ID, ["echo", "a%b"], cwd="/w"),
        )
        assert frame["argv"] == ["echo", "a%b"]

    async def test_a_string_is_not_accepted_on_the_agent_channel(self):
        reg, ws = await _registered()
        result = await reg.send_argv_to_agent(DEVICE_ID, "git status", cwd="C:/work")
        assert result["error_type"] == "invalid_request"
        assert ws.sent == []

    async def test_execute_stream_carries_argv_too(self):
        reg, ws = await _registered()
        stream = reg.stream_argv_to_agent(DEVICE_ID, ["gh", "issue", "list"], cwd="C:/w", timeout=42)
        frame, pending = await _first_frame(ws, anext(stream))
        assert frame["type"] == "execute_stream"
        assert frame["argv"] == ["gh", "issue", "list"]
        assert (frame["origin"], frame["cwd"], frame["timeout"]) == ("agent", "C:/w", 42)
        assert "command" not in frame
        reg.handle_stream_message(DEVICE_ID, {
            "type": "stream_end", "request_id": frame["request_id"],
            "success": True, "exit_code": 0, "stderr": "",
        })
        assert (await asyncio.wait_for(pending, timeout=5))["type"] == "end"


class TestManualTerminalFrames:
    async def test_the_users_line_goes_as_typed_with_its_origin(self):
        reg, ws = await _registered()
        frame, _ = await _dispatch_and_answer(
            reg, ws, reg.send_command_to_agent(DEVICE_ID, "echo one && echo two", timeout=15, cwd="C:/work"),
        )
        assert frame["type"] == "execute"
        assert frame["command"] == "echo one && echo two"
        assert frame["origin"] == "human"
        assert frame["cwd"] == "C:/work"
        assert "argv" not in frame

    async def test_argv_is_not_accepted_on_the_manual_terminal(self):
        reg, ws = await _registered()
        result = await reg.send_command_to_agent(DEVICE_ID, ["echo", "hi"])
        assert result["error_type"] == "invalid_request"
        assert ws.sent == []

    async def test_the_stream_runner_keeps_the_manual_channel_for_a_string(self):
        reg, ws = await _registered()
        frame, pending = await _first_frame(ws, anext(reg.stream_command_from_agent(DEVICE_ID, "npm run dev", cwd="C:/w")))
        assert (frame["type"], frame["command"], frame["origin"]) == ("execute_stream", "npm run dev", "human")
        reg.handle_stream_message(DEVICE_ID, {"type": "stream_end", "request_id": frame["request_id"]})
        await asyncio.wait_for(pending, timeout=5)


class TestTimeoutsAreClampedOnTheServer:
    @pytest.mark.parametrize(
        ("given", "on_the_wire"),
        [(10 ** 9, 600), (0, 1), (-5, 1), ("soon", 60), (None, 60), (2.7, 2), (True, 60)],
        ids=["huge", "zero", "negative", "string", "default", "float", "bool"],
    )
    async def test_the_laptop_never_receives_an_unbounded_timeout(self, given, on_the_wire):
        reg, ws = await _registered()
        frame, _ = await _dispatch_and_answer(reg, ws, reg.send_command_to_agent(DEVICE_ID, "echo hi", timeout=given))
        assert frame["timeout"] == on_the_wire

        frame, _ = await _dispatch_and_answer(
            reg, ws, reg.send_argv_to_agent(DEVICE_ID, ["git", "status"], cwd="C:/w", timeout=given),
        )
        assert frame["timeout"] == on_the_wire

    def test_the_bound_is_a_constant_both_sides_share(self):
        from jarvis.core.constants import MAX_COMMAND_TIMEOUT, MIN_COMMAND_TIMEOUT
        assert (MIN_COMMAND_TIMEOUT, MAX_COMMAND_TIMEOUT) == (1, 600)
        assert protocol.clamp_timeout(10 ** 9, 60) == MAX_COMMAND_TIMEOUT
        assert protocol.clamp_timeout(0, 60) == MIN_COMMAND_TIMEOUT


# ─────────────────────────────────────────────────────────────────────────────
# The LLM tool: run_paired_command
# ─────────────────────────────────────────────────────────────────────────────


async def _run_tool(reg, ws, command, **params):
    """Run run_paired_command against the fake laptop; answer its frame.
    Returns (frame, ToolResult); frame is None when nothing was sent."""
    from jarvis.tools.builtin.paired_shell import RunPairedCommandTool

    tokens = set_pairing_context(
        DEVICE_ID, capabilities=["shell", "git", "write_fs", "network"],
        workspace_root=params.pop("workspace_root", None),
    )
    try:
        pending = asyncio.ensure_future(RunPairedCommandTool().execute({"command": command, **params}))
        frame = None
        for _ in range(200):
            await asyncio.sleep(0)
            if ws.sent:
                frame = ws.sent[-1]
                reg.handle_agent_response(DEVICE_ID, {
                    "type": "result", "request_id": frame["request_id"], "success": True,
                    "stdout": "ok", "stderr": "", "exit_code": 0,
                })
                break
            if pending.done():
                break
        return frame, await asyncio.wait_for(pending, timeout=5)
    finally:
        clear_pairing_context(tokens)


@pytest.fixture()
def laptop_registry(monkeypatch):
    """The LLM tool finds its registry through get_agent_registry — the name
    bound in ITS module, which is why that is the one patched."""
    from jarvis.tools.builtin import paired_shell

    async def make():
        reg, ws = await _registered()
        monkeypatch.setattr(paired_shell, "get_agent_registry", lambda: reg)
        return reg, ws

    return make


class TestRunPairedCommandEmitsArgv:
    async def test_the_tool_sends_argv_with_the_agent_origin(self, laptop_registry):
        reg, ws = await laptop_registry()
        frame, result = await _run_tool(reg, ws, "git status -sb", workspace_root="C:/work")
        assert frame["type"] == "execute"
        assert frame["argv"] == ["git", "status", "-sb"]
        assert frame["origin"] == "agent"
        assert "command" not in frame
        assert result.is_success, result

    async def test_a_cd_prefix_becomes_the_cwd(self, laptop_registry):
        reg, ws = await laptop_registry()
        frame, _ = await _run_tool(reg, ws, 'cd "C:\\My Repo" && npm test', workspace_root="C:/other")
        assert frame["argv"] == ["npm", "test"]
        assert frame["cwd"] == "C:\\My Repo"

    async def test_without_a_cd_the_workspace_is_the_cwd(self, laptop_registry):
        reg, ws = await laptop_registry()
        frame, _ = await _run_tool(reg, ws, "npm test", workspace_root="C:\\work")
        assert frame["cwd"] == "C:\\work"

    async def test_a_relative_cd_resolves_against_the_workspace(self, laptop_registry):
        reg, ws = await laptop_registry()
        frame, _ = await _run_tool(reg, ws, "cd sub/dir && pytest -x", workspace_root="C:\\work")
        assert frame["cwd"] == "C:\\work\\sub\\dir"
        assert frame["argv"] == ["pytest", "-x"]

    async def test_without_a_workspace_or_a_cd_nothing_is_sent(self, laptop_registry):
        """The laptop would only refuse it (no approved cwd); the model gets
        the reason here instead."""
        reg, ws = await laptop_registry()
        frame, result = await _run_tool(reg, ws, "npm test")
        assert frame is None and ws.sent == []
        assert result.is_error
        assert "working directory" in result.error and "cd " in result.error

    async def test_a_command_the_policy_refuses_is_never_sent(self, laptop_registry):
        reg, ws = await laptop_registry()
        frame, result = await _run_tool(reg, ws, "powershell -Command x", workspace_root="C:/work")
        assert frame is None and ws.sent == []
        assert result.is_error and "interpreter shell" in result.error


# ─────────────────────────────────────────────────────────────────────────────
# The phone's manual terminal, through the real routes
# ─────────────────────────────────────────────────────────────────────────────


def _register_frame(capabilities=("ping", "execute")) -> dict:
    return {
        "type": "register", "hostname": "TEST-LAPTOP", "platform": "Windows",
        "protocol_version": protocol.PROTOCOL_VERSION, "agent_version": "test",
        "capabilities": list(capabilities),
    }


class TestManualTerminalRoute:
    def test_the_route_labels_the_command_human_and_keeps_it_as_typed(self, no_admin_key):
        from jarvis.main import app
        with TestClient(app) as client:
            with client.websocket_connect("/api/v1/ws/agents/CHAN0002") as ws:
                ws.send_text(json.dumps(_register_frame()))
                assert json.loads(ws.receive_text())["type"] == "registered"
                with ThreadPoolExecutor(max_workers=2) as pool:
                    pending = pool.submit(
                        client.post, "/api/v1/ws/agents/CHAN0002/execute",
                        json={"command": "cd app && npm run dev", "timeout": 10 ** 12},
                    )
                    frame = json.loads(pool.submit(ws.receive_text).result(timeout=15))
                    ws.send_text(json.dumps({
                        "type": "result", "request_id": frame["request_id"], "success": True,
                        "stdout": "dev server up\n", "stderr": "", "exit_code": 0,
                    }))
                    response = pending.result(timeout=15)
        assert frame["origin"] == "human"
        assert frame["command"] == "cd app && npm run dev"
        assert "argv" not in frame
        # Clamped here, before the laptop ever saw it.
        assert frame["timeout"] == 600
        assert response.json()["stdout"] == "dev server up\n"

    async def test_a_catastrophic_line_is_refused_here_and_never_sent(self, no_admin_key, monkeypatch):
        from jarvis.api.v1 import agent_ws

        reg, ws = await _registered(device_id="CHAN0004")
        monkeypatch.setattr(agent_ws, "get_agent_registry", lambda: reg)

        response = await agent_ws.execute_on_agent("CHAN0004", {"command": "format c: quick"})

        assert response["success"] is False
        assert response["error_type"] == "rejected_command"
        assert ws.sent == []

    async def test_a_timeout_that_is_not_a_number_cannot_break_the_route(self, no_admin_key, monkeypatch):
        from jarvis.api.v1 import agent_ws

        reg, ws = await _registered(device_id="CHAN0005")
        monkeypatch.setattr(agent_ws, "get_agent_registry", lambda: reg)

        frame, response = await _dispatch_and_answer(
            reg, ws, agent_ws.execute_on_agent("CHAN0005", {"command": "echo hi", "timeout": "soon"}),
            device_id="CHAN0005",
        )
        assert frame["timeout"] == 60
        assert response["stdout"] == "ok"

    async def test_the_pairing_routes_are_the_manual_channel_too(self, no_admin_key, monkeypatch):
        """/pairing/devices/{id}/execute has no policy at all today: it is a
        phone-typed command, so it takes the typo-guard and the human label."""
        from jarvis.api.v1 import pairing

        manager = pairing.get_pairing_manager()
        code, phone_id = manager.generate_pairing_code()
        assert manager.verify_pairing_code(code) == phone_id
        reg, ws = await _registered(device_id=code)
        monkeypatch.setattr(pairing, "get_agent_registry", lambda: reg)

        request = pairing.ExecuteCommandRequest(device_id=code, command="echo from the pairing route", timeout=3)
        async def send():
            return await pairing.execute_on_device(code, request, phone_id)
        frame, response = await _dispatch_and_answer(reg, ws, send(), device_id=code)

        assert (frame["origin"], frame["command"]) == ("human", "echo from the pairing route")
        assert response["success"] is True

        blocked = await pairing.execute_on_device(
            code, pairing.ExecuteCommandRequest(device_id=code, command="del /s /q c:\\"), phone_id,
        )
        assert blocked["success"] is False and blocked["error_type"] == "rejected_command"
        assert len(ws.sent) == 1
