"""
External agent endpoints — Claude Code and Jules.

Both act on the paired laptop, on the agent channel: an allow-listed argv
with origin "agent", run there without a shell, inside the workspace
(`cwd`). Free text — the prompt, the issue title and body — reaches the
program through `stdin`, never as part of a command line.

`claude` and `gh` pass the Backend's allow-list but run only after the
laptop user grants them (`jarvis_agent.py --grant claude_code` /
`--grant github_cli`), and only inside a folder the user approved
(`--allow`). A refusal from the laptop is typed, and is relayed to the
phone as it came.
"""

import json
import re
from typing import AsyncIterator, Optional

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from jarvis.api.sse import sse_frame
from jarvis.core.logging import get_logger

router = APIRouter()
logger = get_logger("jarvis.api.mobile.external_agents")

#: `owner/repo`, strictly: it becomes a path segment of a GitHub API call.
_REPO_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")

#: The laptop's refusals — the ones it answers before running anything.
_LAPTOP_REFUSALS = ("grant_required", "workspace_not_approved", "rejected_command", "invalid_cwd")


def _laptop_refusal(result: dict) -> Optional[str]:
    """What the laptop said when it refused to run a command, else None."""
    if result.get("error_type") in _LAPTOP_REFUSALS:
        return result.get("error") or "The laptop refused this command."
    return None


def _not_installed(result: dict) -> bool:
    """The program is not on the laptop at all."""
    if result.get("error_type") == "spawn_failed":
        return "not found on PATH" in (result.get("error") or "")
    stderr = (result.get("stderr") or "").lower()
    return result.get("exit_code", 1) != 0 and ("not found" in stderr or "not recognized" in stderr)


class ClaudeCodeRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    workspace_root: Optional[str] = None
    pairing_code: Optional[str] = None
    continue_session: bool = Field(default=False, description="If true, resumes the previous Claude Code conversation in this workspace")


class JulesRequest(BaseModel):
    intent: str = Field(..., min_length=1, max_length=4000)
    repo: Optional[str] = None
    pairing_code: Optional[str] = None
    workspace_root: Optional[str] = None
    assignee: Optional[str] = Field(
        default="jules",
        description="GitHub username to assign the issue to (set empty to skip assignment)",
    )


class JulesResponse(BaseModel):
    success: bool
    message: str
    issue_url: Optional[str] = None


@router.post("/project/ai/claude-code-stream")
async def claude_code_stream(request: ClaudeCodeRequest):
    """
    Run Claude Code CLI on the paired laptop, stream output back via SSE.

    1. `claude --version` — is it there, and did the laptop grant it?
    2. `claude -p --output-format stream-json --verbose` in the workspace,
       with the prompt on stdin (so a prompt may contain anything at all)
    3. Parse the stream-json output and relay it as SSE events
    """

    async def event_generator() -> AsyncIterator[str]:
        from jarvis.execution_context import set_pairing_context, clear_pairing_context
        from jarvis.devices.agent_registry import get_agent_registry
        from jarvis.security.policy import Capability

        pairing_tokens = None
        code = request.pairing_code

        if not code:
            yield sse_frame({"type": "error", "content": "No pairing code provided. Connect to your laptop first."})
            yield "data: [DONE]\n\n"
            return

        if not request.message.strip():
            yield sse_frame({"type": "error", "content": "Empty message. Please type a question or instruction."})
            yield "data: [DONE]\n\n"
            return

        workspace = (request.workspace_root or "").strip()
        if not workspace:
            yield sse_frame({"type": "error", "content": "Open a folder on the laptop first — Claude Code works inside a workspace."})
            yield "data: [DONE]\n\n"
            return

        try:
            all_caps = [c.value for c in Capability]
            pairing_tokens = set_pairing_context(code, capabilities=all_caps, workspace_root=workspace)

            registry = get_agent_registry()

            yield sse_frame({"type": "thinking", "content": "Connecting to Claude Code on your laptop..."})

            # Step 1: the CLI is there — and the laptop is willing to run it.
            check = await registry.send_argv_to_agent(code, ["claude", "--version"], cwd=workspace, timeout=15)
            refusal = _laptop_refusal(check)
            if refusal:
                yield sse_frame({"type": "error", "content": refusal})
                yield "data: [DONE]\n\n"
                return
            if _not_installed(check):
                yield sse_frame({"type": "error", "content": "Claude Code CLI is not installed on your laptop. Install it with: npm install -g @anthropic-ai/claude-code"})
                yield "data: [DONE]\n\n"
                return

            yield sse_frame({"type": "thinking", "content": "Claude Code is ready. Preparing your request..."})

            # Step 2: the run. The prompt is stdin: data, not a command line.
            argv = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
            if request.continue_session:
                argv.append("--continue")

            yield sse_frame({"type": "tool_call", "tool": "claude_code", "args": {"workspace": workspace, "prompt_preview": request.message[:100]}})

            # Stream Claude Code output line-by-line in real-time
            full_text = ""
            last_text = ""
            stream_error = None

            async for item in registry.stream_argv_to_agent(
                code, argv, cwd=workspace, stdin=request.message, timeout=300,
            ):
                if item["type"] == "chunk":
                    line = item["data"].strip()
                    if not line:
                        continue

                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        # Non-JSON lines are usually Claude Code's pre-stream warnings.
                        # The most important one is the "workspace has not been trusted"
                        # notice, which silently degrades Claude into no-tools mode.
                        low = line.lower()
                        if "not been trusted" in low or "has not been trusted" in low:
                            yield sse_frame({
                                "type": "error",
                                "content": (
                                    "Claude Code can't use tools here: this workspace hasn't been trusted. "
                                    "On your laptop, either run `claude` once interactively in this folder and "
                                    "accept the trust dialog, or set "
                                    'projects["<workspace>"].hasTrustDialogAccepted = true in ~/.claude.json, '
                                    "then retry."
                                ),
                            })
                            yield "data: [DONE]\n\n"
                            return
                        continue

                    evt_type = evt.get("type", "")
                    evt_subtype = evt.get("subtype", "")

                    if evt_type == "system":
                        if evt_subtype == "init":
                            model = evt.get("model", "claude")
                            yield sse_frame({"type": "thinking", "content": f"Claude Code ({model}) initialized in {evt.get('cwd', workspace)}"})
                        elif evt_subtype == "thinking_tokens":
                            tokens = evt.get("estimated_tokens", 0)
                            if tokens > 20:
                                yield sse_frame({"type": "thinking", "content": f"Thinking... ({tokens} tokens)"})

                    elif evt_type == "assistant":
                        msg = evt.get("message", {})
                        for block in msg.get("content", []):
                            block_type = block.get("type", "")
                            if block_type == "thinking":
                                thinking_text = block.get("thinking", "")
                                if thinking_text:
                                    yield sse_frame({"type": "thinking", "content": thinking_text[:500]})
                            elif block_type == "text":
                                text = block.get("text", "")
                                if text and text != last_text:
                                    last_text = text
                                    full_text = text
                                    yield sse_frame({"type": "token", "content": text})
                            elif block_type == "tool_use":
                                tool_name = block.get("name", "unknown")
                                tool_input = block.get("input", {})
                                yield sse_frame({"type": "tool_call", "tool": tool_name, "args": tool_input})
                            elif block_type == "tool_result":
                                content = block.get("content", "")
                                if isinstance(content, list):
                                    content = "\n".join(
                                        c.get("text", "") for c in content if isinstance(c, dict)
                                    )
                                yield sse_frame({"type": "tool_result", "tool": block.get("name", "tool"), "result": {"output": str(content)[:2000], "status": "success"}})

                    elif evt_type == "result":
                        result_text = evt.get("result", "")
                        duration = evt.get("duration_ms", 0)
                        num_turns = evt.get("num_turns", 1)
                        if result_text and result_text != full_text:
                            full_text = result_text
                            yield sse_frame({"type": "token", "content": result_text})
                        info_parts = []
                        if duration:
                            info_parts.append(f"{duration/1000:.1f}s")
                        if num_turns and num_turns > 1:
                            info_parts.append(f"{num_turns} turns")
                        if info_parts:
                            yield sse_frame({"type": "thinking", "content": f"Completed in {' | '.join(info_parts)}"})

                elif item["type"] == "end":
                    exit_code = item.get("exit_code", -1)
                    stderr = item.get("stderr", "")
                    if not item.get("success") and not full_text:
                        error_msg = item.get("error") or stderr or f"Claude Code exited with code {exit_code}"
                        if "ANTHROPIC_API_KEY" in error_msg or "api key" in error_msg.lower():
                            error_msg = "Claude Code needs an API key. Run `claude` on your laptop terminal to authenticate first."
                        elif "rate limit" in error_msg.lower():
                            error_msg = "Rate limited by Anthropic. Please wait a moment and try again."
                        elif "permission" in error_msg.lower() or "trust" in error_msg.lower():
                            error_msg = "Claude Code needs permissions. Run `claude` interactively on your laptop once to accept the trust prompt, then retry."
                        stream_error = error_msg

            if stream_error:
                yield sse_frame({"type": "error", "content": stream_error})
                yield "data: [DONE]\n\n"
                return

            if not full_text:
                full_text = "Claude Code completed with no output."
                yield sse_frame({"type": "token", "content": full_text})

            yield sse_frame({"type": "done", "content": full_text})
            yield "data: [DONE]\n\n"

        except Exception as e:
            logger.exception("Claude Code stream error")
            yield sse_frame({"type": "error", "content": f"Unexpected error: {str(e)}"})
            yield "data: [DONE]\n\n"
        finally:
            if pairing_tokens:
                clear_pairing_context(pairing_tokens)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _is_assignee_error(stderr: str) -> bool:
    """Return True if stderr indicates an assignment/permission problem."""
    low = (stderr or "").lower()
    return any(s in low for s in ("assignee", "collaborator", "not a", "for 'jules'", "404", "validation failed"))


@router.post("/project/ai/jules", response_model=JulesResponse)
async def run_jules_agent(request: JulesRequest):
    """
    Dispatch a task to Jules by creating a GitHub issue in the repo.
    Jules picks up issues assigned to it and works autonomously.

    Everything runs on the paired laptop's `gh` (it holds the login), as
    argv inside the workspace; the issue's title and body go to `gh api`
    as JSON on stdin.
    """
    from jarvis.execution_context import set_pairing_context, clear_pairing_context
    from jarvis.devices.agent_registry import get_agent_registry
    from jarvis.security.policy import Capability

    code = request.pairing_code
    if not code:
        return JulesResponse(success=False, message="No pairing code. Connect to your laptop first.")

    workspace = (request.workspace_root or "").strip()
    if not workspace:
        return JulesResponse(
            success=False,
            message="Open a folder on the laptop first — Jules dispatch works inside a workspace.",
        )

    tokens = None
    try:
        all_caps = [c.value for c in Capability]
        tokens = set_pairing_context(code, capabilities=all_caps, workspace_root=workspace)

        registry = get_agent_registry()

        # Is the GitHub CLI there — and is the laptop willing to run it?
        gh_check = await registry.send_argv_to_agent(code, ["gh", "--version"], cwd=workspace, timeout=15)
        refusal = _laptop_refusal(gh_check)
        if refusal:
            return JulesResponse(success=False, message=refusal)
        if _not_installed(gh_check) or gh_check.get("exit_code", 1) != 0:
            return JulesResponse(
                success=False,
                message="GitHub CLI (gh) is not installed on your laptop. Install it from https://cli.github.com/",
            )

        # Which repo? Given, or the one the workspace belongs to.
        repo = (request.repo or "").strip()
        if not repo:
            view = await registry.send_argv_to_agent(
                code, ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
                cwd=workspace, timeout=15,
            )
            refusal = _laptop_refusal(view)
            if refusal:
                return JulesResponse(success=False, message=refusal)
            repo = (view.get("stdout") or "").strip()
        if not _REPO_NAME.fullmatch(repo):
            return JulesResponse(
                success=False,
                message="Could not detect GitHub repo. Ensure the workspace is a git repo with a remote.",
            )

        title = request.intent[:80]
        body = f"## Task\n\n{request.intent}\n\n---\n*Created from DevPilot mobile app*"

        # Try with the assignee first. GitHub only allows assigning collaborators,
        # so if 'jules' isn't a collaborator (common), retry as a plain issue so the
        # task is still captured instead of failing outright.
        assignee = (request.assignee or "").strip()
        fallback_note = ""
        result = await _create_issue(registry, code, workspace, repo, title, body, assignee)
        refusal = _laptop_refusal(result)
        if refusal:
            return JulesResponse(success=False, message=refusal)

        exit_code = result.get("exit_code", 1)
        stderr = (result.get("stderr") or "").strip()
        if exit_code != 0 and assignee and _is_assignee_error(stderr):
            logger.warning("Jules assignee '%s' failed (%s); retrying without assignee", assignee, stderr[:160])
            result = await _create_issue(registry, code, workspace, repo, title, body, "")
            refusal = _laptop_refusal(result)
            if refusal:
                return JulesResponse(success=False, message=refusal)
            exit_code = result.get("exit_code", 1)
            stderr = (result.get("stderr") or "").strip()
            if exit_code == 0:
                fallback_note = (
                    f" (could not assign to '{assignee}' — created without assignee. "
                    f"Install the Jules GitHub App or invite '{assignee}' as a collaborator.)"
                )

        if exit_code != 0:
            return JulesResponse(success=False, message=stderr or "Failed to create GitHub issue for Jules")

        return JulesResponse(
            success=True,
            message=f"Task dispatched to Jules{fallback_note}",
            issue_url=_issue_url(result.get("stdout") or ""),
        )

    except Exception as e:
        logger.exception("Jules agent error")
        return JulesResponse(success=False, message=str(e))
    finally:
        if tokens:
            clear_pairing_context(tokens)


async def _create_issue(
    registry, code: str, workspace: str, repo: str, title: str, body: str, assignee: str,
) -> dict:
    """`gh api repos/<repo>/issues` with the issue as JSON on stdin — the
    title and the body are the user's text and never touch the command line."""
    issue: dict = {"title": title, "body": body}
    if assignee:
        issue["assignees"] = [assignee]
    return await registry.send_argv_to_agent(
        code,
        ["gh", "api", f"repos/{repo}/issues", "--method", "POST", "--input", "-"],
        cwd=workspace,
        stdin=json.dumps(issue),
        timeout=30,
    )


def _issue_url(stdout: str) -> str:
    """The API answers with the issue as JSON; fall back to scanning lines."""
    try:
        url = json.loads(stdout).get("html_url")
        if url:
            return url
    except (ValueError, AttributeError):
        pass
    for line in stdout.splitlines():
        if "github.com" in line and "/issues/" in line:
            return line.strip()
    return stdout
