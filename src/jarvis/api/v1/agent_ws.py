"""
WebSocket handler for remote agents.

Agents connect via WebSocket to receive commands and send status updates.

Connection gates (in order):
  1. API key (header or query param) — WS handshakes bypass the HTTP
     middleware, so it is enforced here.
  2. Protocol negotiation (`register`) — version and declared capabilities
     are parsed once, by `jarvis.devices.protocol`; an unsupported protocol
     is refused before anything with a side effect happens.
  3. Device token on registration — a device that has enrolled before must
     present the token it was issued; a bare pairing code can no longer
     steal an established laptop's session.
  4. Every frame after `registered` is signed with the per-session secret
     and sequenced — judged by `AgentRegistry.verify_inbound`, which drops
     and counts what is not genuine.

The `register` frame and the `registered` / `registration_denied` replies are
the only unsigned frames: they are what carries the secret, and they are
protected by gates 1–3 and by TLS instead.

After registration the Backend only sends an agent the message types it
declared (its capabilities) — see `AgentRegistry`.
"""

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocketDisconnect, WebSocket
from pydantic import BaseModel, Field

from jarvis.api.middleware.auth import verify_api_key, websocket_rejection_reason
from jarvis.core.constants import DEFAULT_COMMAND_TIMEOUT
from jarvis.devices import device_credentials, protocol
from jarvis.devices.agent_registry import get_agent_registry
from jarvis.core.logging import get_logger
from jarvis.security import hmac_auth

logger = get_logger("jarvis.api.agent_ws")

router = APIRouter(prefix="/ws", tags=["WebSocket"])


def _norm_id(device_id: str) -> str:
    return device_id.strip().upper()


async def _deny_registration(
    websocket: WebSocket,
    device_id: str,
    denial: protocol.RegistrationDenied,
    detail: dict | None = None,
) -> None:
    """Refuse a handshake the same way every time: audit it, tell the agent
    why (typed `registration_denied`), close 1008."""
    from jarvis.security.audit import audit_log

    audit_log(
        "agent_registration_denied",
        pairing_code=device_id,
        detail={"reason": denial.reason, "message": denial.message, **(detail or {})},
        success=False,
    )
    logger.warning(
        "Rejected registration for %s: %s (%s)", device_id, denial.reason, denial.message
    )
    try:
        await websocket.send_text(json.dumps(denial.to_wire()))
        await websocket.close(code=1008, reason=denial.reason)
    except Exception as e:
        logger.debug("Could not deliver registration denial to %s: %s", device_id, e)


@router.websocket("/agents/{device_id}")
async def agent_websocket_endpoint(websocket: WebSocket, device_id: str):
    """
    WebSocket endpoint for remote agents.

    Agent connects here and receives commands from server.
    """
    registry = get_agent_registry()
    did = _norm_id(device_id)

    # Gate 1: API key (WebSocket handshakes are not covered by the HTTP
    # middleware). Accept-then-close so the client sees the reason.
    rejection = websocket_rejection_reason(websocket)
    if rejection:
        try:
            await websocket.accept()
            await websocket.close(code=1008, reason=rejection)
        except Exception:
            pass
        logger.warning("Rejected agent WebSocket %s: %s", did, rejection)
        return

    try:
        await websocket.accept()
        logger.info("Agent connection attempt: %s (path=%.64r)", did, device_id)

        # Wait for the registration frame. Read it raw: a peer can send
        # anything first — binary, oversized, not JSON — and every bit of it
        # is refused by protocol.parse_registration_frame with a typed denial.
        first = await websocket.receive()
        if first["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(first.get("code", 1000))
        outcome = protocol.parse_registration_frame(first.get("text"))

        # Gate 2: protocol negotiation. It runs before anything with a side
        # effect: an agent refused here is neither enrolled (it would never
        # receive the one-time token) nor registered.
        if isinstance(outcome, protocol.RegistrationDenied):
            await _deny_registration(websocket, did, outcome)
            return
        reg = outcome
        hostname, platform = reg.hostname, reg.platform

        # Gate 3: device credential. A known (already-enrolled) device must
        # present the token it was issued at enrollment.
        from jarvis.security.audit import audit_log

        fresh_device_token = None
        try:
            if device_credentials.known(did):
                if reg.device_token and device_credentials.verify(did, reg.device_token):
                    device_credentials.touch(did, hostname)
                else:
                    await _deny_registration(
                        websocket,
                        did,
                        protocol.RegistrationDenied(
                            reason=protocol.DEVICE_TOKEN_MISMATCH,
                            message=(
                                "This pairing code is already pinned to a device. "
                                "Restore that device's token file, or ask the admin to clear the "
                                "credential (DELETE /api/v1/ws/agents/{device_id}/credentials), "
                                "or pair again with a fresh code."
                            ),
                        ),
                        detail={"hostname": hostname},
                    )
                    return
            else:
                fresh_device_token = device_credentials.enroll(did, hostname)
                audit_log(
                    "agent_enrolled",
                    pairing_code=did,
                    detail={"hostname": hostname, "platform": platform},
                    success=True,
                )

            agent = await registry.register_agent(
                device_id=did,
                hostname=hostname,
                platform=platform,
                websocket=websocket,
                protocol_version=reg.protocol_version,
                agent_version=reg.agent_version,
                capabilities=reg.capabilities,
            )

            # Send confirmation with HMAC secret for message signing. The
            # capabilities are the agent's own declaration, echoed back.
            confirmation = {
                "type": "registered",
                "device_id": did,
                "message": f"Welcome {hostname}",
                "session_token": agent.session_token,
                "hmac_secret": agent.hmac_secret,
                "protocol_version": protocol.PROTOCOL_VERSION,
                "capabilities": sorted(agent.capabilities),
            }
            if fresh_device_token is not None:
                # Issued exactly once — the agent must persist it and present it
                # on every future registration.
                confirmation["device_token"] = fresh_device_token
            await websocket.send_text(json.dumps(confirmation))
        except BaseException as exc:
            # Enrolling and telling the agent are one step. The token is shown
            # exactly once, in the frame that just failed to go out (or was
            # cancelled); an enrollment the agent never learned about would
            # lock the laptop out as device-token-mismatch for good.
            if fresh_device_token is not None:
                device_credentials.remove(did)
                audit_log(
                    "agent_enrolled_rolled_back",
                    pairing_code=did,
                    detail={"hostname": hostname, "cause": type(exc).__name__},
                    success=False,
                )
            raise

        logger.info(f"Agent {hostname} registered successfully (HMAC enabled)")

        # Main message loop. Every frame passes the registry's inbound gate
        # first: unsigned, tampered, replayed or clock-skewed frames are
        # dropped and counted there, and never reach the dispatch below.
        while True:
            data = await websocket.receive_text()
            verdict = await registry.verify_inbound(agent, data)
            if isinstance(verdict, hmac_auth.FrameRejected):
                continue
            message = verdict.message

            msg_type = message.get("type")

            if msg_type == "pong":
                registry.update_heartbeat(did)
                logger.debug(f"Heartbeat from {hostname}")

            elif msg_type in protocol.STREAM_TYPES:
                registry.handle_stream_message(did, message)

            elif msg_type in protocol.RESPONSE_TYPES:
                if msg_type == "error":
                    logger.warning(f"Agent error from {hostname}: {message.get('error')}")
                else:
                    logger.debug(f"Command response from {hostname}")
                registry.handle_agent_response(did, message)

            else:
                logger.debug(f"Unknown message from {hostname}: {msg_type}")

    except WebSocketDisconnect:
        logger.info(f"Agent disconnected: {did}")
        current_agent = registry.get_agent(did)
        if current_agent and current_agent.websocket == websocket:
            registry.unregister_agent(did)

    except Exception as e:
        logger.error(f"WebSocket error with agent {did}: {e}")
        current_agent = registry.get_agent(did)
        if current_agent and current_agent.websocket == websocket:
            registry.unregister_agent(did)
        try:
            await websocket.close()
        except Exception as close_err:
            logger.debug("WebSocket close after error: %s", close_err)


@router.get("/agents")
async def list_agents():
    """List all connected agents."""
    registry = get_agent_registry()
    agents = registry.list_agents()
    return {
        "count": len(agents),
        "agents": [agent.to_dict() for agent in agents]
    }


@router.get("/agents/{device_id}")
async def get_agent_status(device_id: str):
    """Get status of a specific agent."""
    registry = get_agent_registry()
    agent = registry.get_agent(_norm_id(device_id))

    if not agent:
        return {
            "success": False,
            "error": "Agent not found"
        }

    return {
        "success": True,
        "agent": agent.to_dict()
    }


@router.post("/agents/{device_id}/execute")
async def execute_on_agent(device_id: str, request: dict):
    """The phone's MANUAL TERMINAL: execute a human-typed command on the agent.

    Trust model: the command comes from the user's own phone terminal, so
    shell semantics are kept and the line is sent as typed — labelled
    origin "human" — after the catastrophic-typo guard. The laptop then
    requires its `manual_terminal` grant and logs it as human.
    (Agent/LLM-generated commands go through the strict argv policy in
    run_paired_command instead.)
    """
    from jarvis.security.command_policy import assess_human_command
    from jarvis.security.audit import audit_log

    registry = get_agent_registry()

    command = request.get("command")
    timeout = protocol.clamp_timeout(request.get("timeout"), DEFAULT_COMMAND_TIMEOUT)
    cwd = request.get("cwd")

    if not command or not isinstance(command, str):
        return protocol.failure(protocol.INVALID_REQUEST, "command is required")

    decision = assess_human_command(command)
    if not decision.allowed:
        audit_log(
            "direct_execute_blocked",
            pairing_code=device_id,
            detail={"command": command, "reason": decision.reason, "origin": protocol.ORIGIN_HUMAN},
            success=False,
        )
        return protocol.failure(protocol.REJECTED_COMMAND, decision.reason or "Command not allowed")

    result = await registry.send_command_to_agent(
        device_id.strip().upper(),
        command,
        timeout,
        cwd=cwd,
    )

    audit_log(
        "direct_execute",
        pairing_code=device_id,
        detail={"command": command, "timeout": timeout, "cwd": cwd, "origin": protocol.ORIGIN_HUMAN},
        success=bool(result.get("success")),
    )
    return result


@router.delete("/agents/{device_id}/credentials")
async def clear_device_credential(device_id: str, _: str = Depends(verify_api_key)):
    """
    Forget a paired device's enrolled credential (requires API key).

    Use to evict a lost/stolen laptop, or to let a laptop that lost its
    token file re-enroll with just its pairing code.
    """
    did = _norm_id(device_id)
    removed = device_credentials.remove(did)
    return {
        "success": removed,
        "device_id": did,
        "message": "Credential removed — the device may re-enroll with its pairing code"
        if removed else "No credential stored for this device",
    }


class FsListBody(BaseModel):
    path: str
    show_hidden: bool = False


class FsReadBody(BaseModel):
    path: str
    max_lines: int = Field(default=500, ge=1, le=50_000)


class FsWriteBody(BaseModel):
    path: str
    content: str
    create_backup: bool = True


class FsInfoBody(BaseModel):
    path: str


def _agent_unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=503, detail=detail)


@router.post("/agents/{device_id}/fs/list")
async def agent_fs_list(device_id: str, body: FsListBody) -> dict[str, Any]:
    """List a directory on the paired laptop (remote agent filesystem)."""
    registry = get_agent_registry()
    did = _norm_id(device_id)
    raw = await registry.send_agent_request(
        did,
        {
            "type": "directory_list",
            "path": body.path,
            "show_hidden": body.show_hidden,
        },
        wait_timeout=120,
    )
    if raw.get("_offline"):
        raise _agent_unavailable(
            "Paired laptop is offline or the agent is not connected. Open the agent on that PC."
        )
    if not raw.get("success"):
        err = raw.get("error") or "Directory listing failed"
        return {
            "path": body.path,
            "files": [],
            "count": 0,
            "error": err,
            "error_type": raw.get("error_type"),
        }
    files = raw.get("files") or []
    return {
        "path": raw.get("path") or body.path,
        "files": files,
        "count": int(raw.get("count") if raw.get("count") is not None else len(files)),
        "error": raw.get("error"),
    }


@router.post("/agents/{device_id}/fs/read")
async def agent_fs_read(device_id: str, body: FsReadBody) -> dict[str, Any]:
    """Read a text file on the paired laptop (remote agent filesystem)."""
    registry = get_agent_registry()
    did = _norm_id(device_id)
    raw = await registry.send_agent_request(
        did,
        {
            "type": "file_read",
            "path": body.path,
            "max_lines": body.max_lines,
        },
        wait_timeout=120,
    )
    if raw.get("_offline"):
        raise _agent_unavailable(
            "Paired laptop is offline or the agent is not connected. Open the agent on that PC."
        )
    if not raw.get("success"):
        return {
            "path": body.path,
            "content": "",
            "lines": 0,
            "language": "text",
            "size": 0,
            "error": raw.get("error") or "Failed to read file",
            "error_type": raw.get("error_type"),
        }
    return {
        "path": raw.get("path") or body.path,
        "content": raw.get("content") or "",
        "lines": int(raw.get("lines") or 0),
        "language": raw.get("language") or "text",
        "size": int(raw.get("size") or 0),
        "error": raw.get("error"),
    }


@router.post("/agents/{device_id}/fs/write")
async def agent_fs_write(device_id: str, body: FsWriteBody) -> dict[str, Any]:
    """Write a text file on the paired laptop (remote agent filesystem)."""
    registry = get_agent_registry()
    did = _norm_id(device_id)
    raw = await registry.send_agent_request(
        did,
        {
            "type": "file_write",
            "path": body.path,
            "content": body.content,
            "create_backup": body.create_backup,
        },
        wait_timeout=120,
    )
    if raw.get("_offline"):
        raise _agent_unavailable(
            "Paired laptop is offline or the agent is not connected. Open the agent on that PC."
        )
    if not raw.get("success"):
        return {
            "success": False,
            "path": body.path,
            "message": raw.get("error") or "Failed to write file",
            "error_type": raw.get("error_type"),
            "backup_path": raw.get("backup_path"),
        }
    return {
        "success": True,
        "path": raw.get("path") or body.path,
        "message": raw.get("message") or "File saved successfully",
        "backup_path": raw.get("backup_path"),
        "bytes_written": int(raw.get("bytes_written") or 0),
    }


@router.post("/agents/{device_id}/fs/info")
async def agent_fs_info(device_id: str, body: FsInfoBody) -> dict[str, Any]:
    """Project/folder metadata on the paired laptop."""
    registry = get_agent_registry()
    did = _norm_id(device_id)
    raw = await registry.send_agent_request(
        did,
        {"type": "project_info", "path": body.path},
        wait_timeout=120,
    )
    if raw.get("_offline"):
        raise _agent_unavailable(
            "Paired laptop is offline or the agent is not connected. Open the agent on that PC."
        )
    if not raw.get("success"):
        return {
            "path": body.path,
            "name": "",
            "type": "Unknown",
            "code_files": 0,
            "has_git": False,
            "has_package_json": False,
            "has_requirements": False,
            "error": raw.get("error") or "Failed to read project info",
            "error_type": raw.get("error_type"),
        }
    return {
        "path": raw.get("path") or body.path,
        "name": raw.get("name") or "",
        "type": raw.get("project_type") or raw.get("type") or "Unknown",
        "code_files": int(raw.get("code_files") or 0),
        "has_git": bool(raw.get("has_git")),
        "has_package_json": bool(raw.get("has_package_json")),
        "has_requirements": bool(raw.get("has_requirements")),
        "error": raw.get("error"),
    }


class FsSearchBody(BaseModel):
    query: str
    path: str
    max_results: int = Field(default=50, ge=1, le=500)
    case_sensitive: bool = False
    file_pattern: str | None = None


@router.post("/agents/{device_id}/fs/search")
async def agent_fs_search(device_id: str, body: FsSearchBody) -> dict[str, Any]:
    """Search files on the paired laptop for a text pattern."""
    registry = get_agent_registry()
    did = _norm_id(device_id)
    raw = await registry.send_agent_request(
        did,
        {
            "type": "file_search",
            "query": body.query,
            "path": body.path,
            "max_results": body.max_results,
            "case_sensitive": body.case_sensitive,
            "file_pattern": body.file_pattern,
        },
        wait_timeout=120,
    )
    if raw.get("_offline"):
        raise _agent_unavailable(
            "Paired laptop is offline or the agent is not connected."
        )
    if not raw.get("success"):
        return {
            "results": [],
            "total_matches": 0,
            "error": raw.get("error") or "Search failed",
            "error_type": raw.get("error_type"),
        }
    return {
        "results": raw.get("results") or [],
        "total_matches": int(raw.get("total_matches") or 0),
        "error": raw.get("error"),
    }


__all__ = ["router"]
