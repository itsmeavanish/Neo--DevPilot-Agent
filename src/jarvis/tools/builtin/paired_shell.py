"""
Execute shell commands on the WebSocket-paired laptop agent.

Security model: the command is LLM-generated, therefore untrusted. It is
parsed and allowlisted by `assess_agent_command` (platform-aware, using
the registered agent's OS) and what goes over the WebSocket is the parsed
ARGV with origin "agent" — never a shell string. The laptop agent runs it
without a shell, after applying the same allow-list again and checking
that the working directory is inside one of its approved roots.
"""

from __future__ import annotations

from typing import Any, ClassVar

from jarvis.tools.base import BaseTool, ToolResult
from jarvis.tools.registry import tool_registry
from jarvis.core.constants import RiskLevel, DEFAULT_COMMAND_TIMEOUT
from jarvis.core.logging import get_logger
from jarvis.devices.protocol import ORIGIN_AGENT, clamp_timeout, cwd_error
from jarvis.execution_context import get_pairing_code, get_capabilities, get_workspace_root
from jarvis.devices.agent_registry import get_agent_registry
from jarvis.security.command_policy import assess_agent_command
from jarvis.security.audit import audit_log
from jarvis.tools.builtin.paired_path import resolve_paired_path

logger = get_logger("jarvis.tools.paired_shell")


@tool_registry.register
class RunPairedCommandTool(BaseTool):
    """Run a shell command on the laptop connected with the user's pairing code."""

    name: ClassVar[str] = "run_paired_command"
    description: ClassVar[str] = (
        "Execute one command on the paired remote laptop. No shell: chaining "
        "(&, |, ;, &&), pipes and redirection are rejected. The command runs in "
        "the workspace, or in the directory given as `cwd`, or as "
        "`cd <dir> && <cmd>`. Commands are parsed and allowlisted (by bare "
        "program name) before execution. A program that runs code (python, "
        "node, npm, ...) runs only after the laptop user grants `run_code`; "
        "until then the laptop refuses it with the command that grants it."
    )
    risk_level: ClassVar[RiskLevel] = RiskLevel.HIGH
    timeout: ClassVar[int] = DEFAULT_COMMAND_TIMEOUT

    schema: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Command to run on the paired laptop, e.g. \"git status\"",
            },
            "cwd": {
                "type": "string",
                "description": "Working directory on the laptop (optional; defaults to the workspace)",
            },
            "timeout": {"type": "integer", "minimum": 1, "maximum": 600},
        },
        "required": ["command"],
    }

    async def execute(self, params: dict[str, Any]) -> ToolResult:
        command = (params.get("command") or "").strip()
        timeout = clamp_timeout(params.get("timeout"), self.timeout)
        code = get_pairing_code()
        if not code:
            return ToolResult.failure(
                "No pairing context: open Autonomous/Mission flow with a pairing code."
            )

        caps = get_capabilities()

        registry = get_agent_registry()
        agent = registry.get_agent(code)
        agent_platform = "windows"
        if agent is not None:
            plat = str(getattr(agent, "platform", "") or "").lower()
            if plat and not plat.startswith("win"):
                agent_platform = "posix"

        decision, parsed = assess_agent_command(command, agent_platform)
        if not decision.allowed or parsed is None:
            audit_log(
                "paired_shell_blocked",
                pairing_code=code,
                detail={"command": command, "reason": decision.reason},
                success=False,
            )
            return ToolResult.failure(decision.reason or "Command not allowed")

        # Capability checks on the PARSED decision — these now mean something.
        if not caps & {"shell", "git"}:
            audit_log(
                "paired_shell_blocked",
                pairing_code=code,
                detail={"command": command, "reason": "capability shell/git not granted"},
                success=False,
            )
            return ToolResult.failure("Capability 'shell' or 'git' not granted for this session")

        if decision.risk == "medium" and "write_fs" not in caps:
            audit_log(
                "paired_shell_blocked",
                pairing_code=code,
                detail={"command": command, "reason": "mutating command requires write_fs"},
                success=False,
            )
            return ToolResult.failure("Mutating command requires the write_fs capability")

        if parsed.base_command in ("curl", "wget") and "network" not in caps:
            return ToolResult.failure("Network commands require the network capability")

        cwd, bad_cwd = self._working_directory(parsed.cwd or params.get("cwd"))
        if bad_cwd:
            audit_log(
                "paired_shell_blocked",
                pairing_code=code,
                detail={"command": command, "reason": bad_cwd},
                success=False,
            )
            return ToolResult.failure(bad_cwd)

        audit_log(
            "paired_shell_exec",
            pairing_code=code,
            detail={
                "argv": list(parsed.argv)[:32], "cwd": cwd, "risk": decision.risk, "origin": ORIGIN_AGENT,
            },
            success=None,
        )
        try:
            raw = await registry.send_argv_to_agent(
                code, parsed.argv, cwd=cwd, timeout=timeout,
            )
        except Exception as e:
            logger.exception("Paired command failed")
            audit_log("paired_shell_exec", pairing_code=code, detail={"error": str(e)}, success=False)
            return ToolResult.failure(str(e))

        if raw.get("_offline"):
            return ToolResult.failure(raw.get("error") or "Paired laptop is offline")

        ok = bool(raw.get("success"))  # never default a missing flag to success
        out = {
            "stdout": raw.get("stdout", ""),
            "stderr": raw.get("stderr", ""),
            "exit_code": raw.get("exit_code", -1),
        }
        audit_log("paired_shell_exec", pairing_code=code, detail={"exit_code": out["exit_code"]}, success=ok)
        if ok:
            return ToolResult.success(out)
        err = raw.get("error") or raw.get("stderr") or "Command failed"
        return ToolResult.failure(f"{err} (exit {out['exit_code']})")

    @staticmethod
    def _working_directory(cwd: object) -> tuple[str | None, str | None]:
        """The directory the command runs in, or the reason it cannot.

        An agent-channel command always runs inside an approved root on the
        laptop, so it always needs a working directory: the `cd <dir> &&`
        prefix, else the `cwd` parameter, else the session's workspace.
        A relative one resolves against the workspace and may not leave it
        (the server's own check, the same as for a file path). An absolute
        one is sent as given: which folders are approved is the laptop's
        to judge, and it answers `workspace_not_approved` for the rest.
        """
        workspace = get_workspace_root()
        if cwd is None or not str(cwd).strip():
            if workspace:
                return workspace, None
            return None, (
                "No working directory: an agent command runs inside a folder on the laptop. "
                "Open a workspace, pass `cwd`, or write the command as `cd <dir> && <cmd>`."
            )
        wanted = str(cwd).strip()
        if not cwd_error(wanted):
            return wanted, None
        if workspace:
            resolved, err = resolve_paired_path(wanted, workspace)
            if err:
                return None, f"Working directory: {err}"
            return resolved, None
        return None, (
            "Working directory must be an absolute path on the laptop (or start with ~), "
            "or open a workspace and use a path relative to it."
        )


__all__ = ["RunPairedCommandTool"]
