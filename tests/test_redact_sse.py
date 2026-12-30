"""
Every Server-Sent-Event emitter builds its frames with one builder, so a frame
is the JSON of a redacted *structure* — never a regex run over serialised JSON.
A leaky source is driven through each of the four emitters:

* `/project/ai/agent-stream`      — the ReAct loop, tool output
* `/api/v1/agent/chat/stream`     — the ReAct loop behind chat
* `/project/ai/ask-stream`        — the model's streamed text
* `/project/ai/claude-code-stream` — the laptop's Claude Code, relayed

Every secret is a fake, low-entropy placeholder (tests/redaction_fixtures.py).
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from tests.redaction_fixtures import (
    FAKE_ROUTER_KEY,
    OPAQUE,
    PASSWORD,
    leaky_output,
    leaky_output_masked,
)

DEVICE = "E69B43"
#: What every emitter must end with.
DONE = "data: [DONE]\n\n"


@pytest.fixture
def client():
    from jarvis.main import app

    return TestClient(app)


def _frames(body: str) -> list[dict]:
    """Every frame of an SSE body, parsed. `json.loads` raising IS the failure
    this module exists to catch: a frame nobody can parse is a broken stream."""
    payloads = [line[6:] for line in body.splitlines() if line.startswith("data: ")]
    assert DONE in body, "the stream must end with [DONE]"
    for secret in (FAKE_ROUTER_KEY.removeprefix("freellmapi-"), OPAQUE, PASSWORD):
        assert secret not in body
    return [json.loads(payload) for payload in payloads if payload != "[DONE]"]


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
            text = json.dumps({"action": "final_answer", "answer": f"Your service key is {FAKE_ROUTER_KEY}."})
        return LLMResponse(content=text, model="fake")


@pytest.fixture
def leaky_tool(monkeypatch):
    """A registered tool whose output carries credentials, like a read `.env`
    would — and the fake provider that calls it."""
    from typing import ClassVar

    import jarvis.llm.ai_service
    from jarvis.core.constants import RiskLevel
    from jarvis.tools.base import BaseTool, ToolResult
    from jarvis.tools.registry import tool_registry

    class LeakyTool(BaseTool):
        name: ClassVar[str] = "leaky_test_tool"
        description: ClassVar[str] = "Returns output that contains credentials."
        risk_level: ClassVar[RiskLevel] = RiskLevel.LOW
        schema: ClassVar[dict] = {"type": "object", "properties": {}}

        async def execute(self, params: dict) -> ToolResult:
            return ToolResult.success(leaky_output())

    tool_registry.register(LeakyTool)

    async def fake_client(**kwargs):
        return FakeProvider()

    monkeypatch.setattr(jarvis.llm.ai_service, "get_streaming_llm_client", fake_client)
    yield LeakyTool
    tool_registry.unregister(LeakyTool.name)


def _assert_tool_frames(frames: list[dict], answer_type: str) -> None:
    (tool_result,) = (frame for frame in frames if frame["type"] == "tool_result")
    (answer,) = (frame for frame in frames if frame["type"] == answer_type)

    # The tool's structure and wording survive; only the credentials go.
    assert tool_result["tool"] == "leaky_test_tool"
    assert tool_result["result"]["status"] == "success"
    assert tool_result["result"]["output"] == leaky_output_masked()
    # In prose only a key's SHAPE gives it away: a vendor prefix is kept as
    # the label of what was removed.
    assert answer["content"] == "Your service key is freellmapi-[REDACTED]."


class TestAgentStream:
    def test_tool_output_and_the_answer_are_redacted(
        self, client, no_admin_key, fresh_data_dir, leaky_tool
    ):
        with client.stream(
            "POST", "/project/ai/agent-stream", json={"message": "show the service key", "max_steps": 4}
        ) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())

        frames = _frames(body)
        assert frames[0]["type"] == "session"
        assert frames[-1] == {"type": "done", "content": "Your service key is freellmapi-[REDACTED].", "usage": {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        }}
        _assert_tool_frames(frames, "token")


class TestChatStream:
    def test_tool_output_and_the_answer_are_redacted(
        self, client, no_admin_key, fresh_data_dir, leaky_tool
    ):
        with client.stream(
            "POST", "/api/v1/agent/chat/stream", json={"message": "show the service key"}
        ) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())

        frames = _frames(body)
        assert frames[0]["type"] == "session"
        _assert_tool_frames(frames, "chunk")


class TestAskStream:
    def test_streamed_model_text_is_redacted(self, client, no_admin_key, fresh_data_dir, monkeypatch):
        import jarvis.llm.ai_service
        from tests.redaction_fixtures import curl_user

        chunks = [
            f'Set it with: set "OPENAI_API_KEY={OPAQUE}" ',
            curl_user(f"alice:{PASSWORD}"),
            f"\nand the service key is {FAKE_ROUTER_KEY}.",
        ]

        async def leaky_stream(*args, **kwargs):
            for chunk in chunks:
                yield chunk

        monkeypatch.setattr(jarvis.llm.ai_service, "generate_chat_stream", leaky_stream)

        with client.stream("POST", "/project/ai/ask-stream", json={"prompt": "how do I call it"}) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())

        frames = _frames(body)
        assert frames[0]["type"] == "session"
        expected = [
            'Set it with: set "OPENAI_API_KEY=[REDACTED]" ',
            curl_user("alice:[REDACTED]"),
            "\nand the service key is freellmapi-[REDACTED].",
        ]
        assert [frame["content"] for frame in frames if frame["type"] == "token"] == expected
        assert frames[-1] == {"type": "done", "content": "".join(expected)}


class LaptopFake:
    """Answers the registry the way the Laptop Agent does, from a script: what
    `claude --version` prints, and what the streamed run emits line by line.

    Agent channel (#25): every frame carries an `argv`, and the run's prompt
    reaches the program on stdin."""

    def __init__(self, registry, stream_lines):
        self.registry = registry
        self.stream_lines = stream_lines
        self.commands = []

    async def send_text(self, data):
        message = json.loads(data)
        kind, reply = message["type"], {"request_id": message["request_id"]}
        if kind == "execute":
            self.commands.append(message["argv"])
            stdout = "2.1.0 (Claude Code)" if message["argv"] == ["claude", "--version"] else "Windows"
            reply.update({"type": "result", "success": True, "stdout": stdout, "stderr": "", "exit_code": 0})
            self.registry.handle_agent_response(DEVICE, reply)
        elif kind == "execute_stream":
            for line in self.stream_lines:
                self.registry.handle_stream_message(
                    DEVICE, {"type": "stream_chunk", "request_id": message["request_id"], "data": line}
                )
            self.registry.handle_stream_message(
                DEVICE,
                {"type": "stream_end", "request_id": message["request_id"],
                 "success": True, "stderr": "", "exit_code": 0},
            )

    async def close(self):
        pass


class TestClaudeCodeRelay:
    """The laptop's Claude Code speaks stream-json; the relay turns each line
    into frames. A `Read` of a `.env` comes back as a tool result."""

    TOOL_OUTPUT = "\n".join([
        leaky_output()["env"], "Authorization: Bearer " + OPAQUE, leaky_output()["cli"],
    ])
    TOOL_OUTPUT_MASKED = "\n".join([
        leaky_output_masked()["env"], "Authorization: Bearer [REDACTED]", leaky_output_masked()["cli"],
    ])
    STREAM_LINES = [
        json.dumps({"type": "system", "subtype": "init", "model": "opus", "cwd": "C:\\proj"}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": ".env"}},
            {"type": "tool_result", "name": "Read", "content": TOOL_OUTPUT},
            {"type": "text", "text": f"Your service key is {FAKE_ROUTER_KEY}."},
        ]}}),
    ]
    ANSWER = "Your service key is freellmapi-[REDACTED]."

    def test_tool_results_and_text_from_the_laptop_are_redacted(self, client, no_admin_key, fresh_data_dir):
        from jarvis.devices import protocol
        from jarvis.devices.agent_registry import get_agent_registry

        registry = get_agent_registry()
        asyncio.run(registry.register_agent(  # the handshake is covered elsewhere; it only needs to register
            device_id=DEVICE, hostname="LAPTOP-1", platform="Windows",
            websocket=LaptopFake(registry, self.STREAM_LINES),
            protocol_version=protocol.PROTOCOL_VERSION, agent_version="test",
            capabilities=protocol.REQUEST_TYPES,
        ))
        try:
            with client.stream(
                "POST",
                "/project/ai/claude-code-stream",
                # The run happens inside a workspace; its path is data like any other.
                json={"message": "show the service key", "pairing_code": DEVICE, "workspace_root": "C:\\proj"},
            ) as response:
                assert response.status_code == 200
                body = "".join(response.iter_text())
        finally:
            registry.unregister_agent(DEVICE)

        frames = _frames(body)
        # Paths and arguments pass through untouched.
        assert {"type": "thinking", "content": "Claude Code (opus) initialized in C:\\proj"} in frames
        assert {"type": "tool_call", "tool": "Read", "args": {"file_path": ".env"}} in frames
        assert {
            "type": "tool_result", "tool": "Read",
            "result": {"output": self.TOOL_OUTPUT_MASKED, "status": "success"},
        } in frames
        assert {"type": "token", "content": self.ANSWER} in frames
        assert frames[-1] == {"type": "done", "content": self.ANSWER}

    def test_an_unpaired_request_is_refused_cleanly(self, client, no_admin_key, fresh_data_dir):
        with client.stream("POST", "/project/ai/claude-code-stream", json={"message": "hello"}) as response:
            body = "".join(response.iter_text())

        frames = _frames(body)
        assert frames == [{"type": "error", "content": "No pairing code provided. Connect to your laptop first."}]
