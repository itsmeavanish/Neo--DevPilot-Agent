"""
Tests for ToolInvoker — the single validate → authorize → execute gate.

Every outcome is a value (ToolResult); no exception crosses the boundary,
and each failure mode carries a reason the LLM can act on.
"""

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from jarvis.agent.invoker import ToolInvoker
from jarvis.core.constants import RiskLevel
from jarvis.tools.base import BaseTool, ToolResult
from jarvis.tools.registry import ToolRegistry


@dataclass
class _Probe:
    received: dict | None = None


class EchoTool(BaseTool):
    name = "echo_tool"
    description = "Echoes the message."
    risk_level = RiskLevel.LOW
    schema = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
    }

    def __init__(self, probe=None):
        self.probe = probe
        super().__init__()

    async def execute(self, params: dict) -> ToolResult:
        if self.probe is not None:
            self.probe.received = params
        return ToolResult.success(params.get("message", ""))


class SleepingTool(BaseTool):
    name = "sleep_tool"
    description = "Sleeps."
    risk_level = RiskLevel.LOW
    schema = {"type": "object", "properties": {}}

    async def execute(self, params: dict) -> ToolResult:
        await asyncio.sleep(5)
        return ToolResult.success("slept")


class ExplodingTool(BaseTool):
    name = "explode_tool"
    description = "Always raises."
    risk_level = RiskLevel.LOW
    schema = {"type": "object", "properties": {}}

    async def execute(self, params: dict) -> ToolResult:
        raise RuntimeError("boom")


class CriticalTool(BaseTool):
    name = "critical_tool"
    description = "Critical risk."
    risk_level = RiskLevel.CRITICAL
    schema = {"type": "object", "properties": {}}

    async def execute(self, params: dict) -> ToolResult:
        return ToolResult.success("ran")


def _registry(*tools) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools:
        registry.register_instance(tool)
    return registry


class TestValidationBoundary:
    def test_unknown_tool_is_a_value_not_an_exception(self):
        invoker = ToolInvoker(_registry(EchoTool()))
        result = asyncio.run(invoker.invoke("nope_tool", {}))
        assert result.is_error
        assert "not found" in result.error
        assert "echo_tool" in result.error  # model learns what exists

    def test_schema_violation_rejected_before_execution(self):
        probe = _Probe()
        invoker = ToolInvoker(_registry(EchoTool(probe)))
        result = asyncio.run(invoker.invoke("echo_tool", {"message": 123}))
        assert result.is_error
        assert "Invalid arguments" in result.error
        assert probe.received is None  # never reached the tool

    def test_missing_required_param_rejected(self):
        invoker = ToolInvoker(_registry(EchoTool()))
        result = asyncio.run(invoker.invoke("echo_tool", {}))
        assert result.is_error

    def test_valid_params_reach_the_tool(self):
        probe = _Probe()
        invoker = ToolInvoker(_registry(EchoTool(probe)))
        result = asyncio.run(invoker.invoke("echo_tool", {"message": "hi"}))
        assert result.is_success
        assert result.output == "hi"
        assert probe.received == {"message": "hi"}


class TestExecutionSafety:
    def test_tool_exception_is_a_value(self):
        invoker = ToolInvoker(_registry(ExplodingTool()))
        result = asyncio.run(invoker.invoke("explode_tool", {}))
        assert result.is_error
        assert "boom" in result.error

    def test_timeout_is_a_value(self):
        invoker = ToolInvoker(_registry(SleepingTool()))
        result = asyncio.run(invoker.invoke("sleep_tool", {}, timeout=1))
        assert result.is_error
        assert "timed out" in result.error

    def test_critical_risk_refused(self):
        invoker = ToolInvoker(_registry(CriticalTool()))
        result = asyncio.run(invoker.invoke("critical_tool", {}))
        assert result.is_error
        assert "critical" in result.error.lower()

    def test_paired_tool_requires_pairing_context(self):
        # run_paired_command is registered in the global registry; build a
        # fresh registry with it via the builtin module.
        from jarvis.tools.builtin.paired_shell import RunPairedCommandTool
        invoker = ToolInvoker(_registry(RunPairedCommandTool()))
        result = asyncio.run(invoker.invoke("run_paired_command", {"command": "git status"}))
        assert result.is_error
        assert "pairing" in result.error.lower()


class TestResultUnion:
    def test_success_and_error_are_disjoint(self):
        ok = ToolResult.success("out")
        bad = ToolResult.failure("why")
        assert ok.status == "success" and ok.error is None
        assert bad.status == "error" and bad.error == "why"
        # A result can never be both:
        assert not (ok.is_success and ok.error)
        assert not (bad.is_error and bad.is_success)

    def test_failure_never_swallows_none_error(self):
        assert ToolResult.failure("").error == "Unknown error"

    def test_outcome_union_view(self):
        from jarvis.tools.base import ToolFailure, ToolSuccess
        assert isinstance(ToolResult.success("x").outcome, ToolSuccess)
        assert isinstance(ToolResult.failure("x").outcome, ToolFailure)


class TestPairedSessionGating:
    """Local tools act on the WRONG machine in paired sessions."""

    def test_local_tool_denied_in_paired_session_with_pointer(self):
        from jarvis.execution_context import set_pairing_context, clear_pairing_context
        from jarvis.tools.builtin.shell import RunCommandTool
        invoker = ToolInvoker(_registry(RunCommandTool()))
        tokens = set_pairing_context("AB12CD", capabilities=["shell"], workspace_root=None)
        try:
            result = asyncio.run(invoker.invoke("run_command", {"command": "git status"}))
            assert result.is_error
            assert "paired session" in result.error
            assert "run_paired_command" in result.error
        finally:
            clear_pairing_context(tokens)

    def test_local_tool_allowed_without_pairing(self):
        from jarvis.tools.builtin.shell import RunCommandTool
        invoker = ToolInvoker(_registry(RunCommandTool()))
        # Plain Ubuntu ships `python3` but no `python`: address this
        # interpreter by whatever name it has on PATH.
        python = Path(sys.executable).name
        result = asyncio.run(invoker.invoke("run_command", {"command": f"{python} --version"}))
        assert result.is_success  # local session: acts on this machine, correct

    def test_react_loop_hides_local_tools_in_paired_session(self):
        from jarvis.agent.react_loop import ReactAgentLoop
        from jarvis.tools.builtin.paired_fs import PairedReadFileTool
        from jarvis.tools.builtin.shell import RunCommandTool

        registry = _registry(RunCommandTool(), PairedReadFileTool())
        loop = ReactAgentLoop(llm_client=object(), registry=registry)

        local = loop._tools_for({})
        paired = loop._tools_for({"pairing_code": "AB12CD"})
        local_names = {t["function"]["name"] for t in local}
        paired_names = {t["function"]["name"] for t in paired}
        assert "run_command" in local_names
        assert "run_command" not in paired_names
        assert "paired_read_file" in paired_names

    def test_compact_prompt_omits_local_tools_in_paired_session(self):
        from jarvis.agent.react_loop import ReactAgentLoop
        from jarvis.tools.builtin.shell import RunCommandTool

        registry = _registry(RunCommandTool())
        loop = ReactAgentLoop(llm_client=object(), registry=registry)
        assert "run_command" in loop._build_compact_tools({})
        assert "run_command" not in loop._build_compact_tools({"pairing_code": "AB12CD"})
