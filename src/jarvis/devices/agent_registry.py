"""
Agent Registration and Connection Management.

When remote agents connect via WebSocket, they register themselves.
Phone can then communicate with these agents.

Every dispatch to an agent is gated on what it declared at `register` (its
capabilities — see `jarvis.devices.protocol`), and every failure comes back
as a value: `success: False`, a machine-readable `error_type` and a
human-readable `error`.
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Dict, Iterable, Optional, Any
from dataclasses import dataclass, field

from jarvis.core.identifiers import normalize_device_id
from jarvis.core.logging import get_logger
from jarvis.devices import protocol

logger = get_logger("jarvis.devices.agent_registry")


def normalize_agent_device_id(device_id: str) -> str:
    """Device ids are case-insensitive; registry keys are always in canonical
    form. One rule for the whole codebase — see `normalize_device_id`."""
    return normalize_device_id(device_id)


def is_agent_unavailable(response: Any) -> bool:
    """Type-safe check for the offline sentinel in agent request responses.

    `send_agent_request` marks offline/timeout outcomes with
    `_offline: True`; this is the ONLY sanctioned way to test for it.
    """
    return bool(isinstance(response, dict) and response.get("_offline"))


def _failure(error_type: str, error: str, **extra: Any) -> dict:
    """A typed error value — the only shape the registry fails in."""
    return {"success": False, "error_type": error_type, "error": error, **extra}


async def _close_quietly(websocket: Any) -> None:
    try:
        await websocket.close()
    except Exception as e:
        logger.debug("Could not close an agent socket: %s", e)


def _settle_waiters(agent: RegisteredAgent, error_type: str, error: str) -> None:
    """Answer everything waiting on `agent` with one typed error.

    Used when the connection a waiter is talking to is gone for good: the
    waiters would otherwise sit out their full timeout on a socket that can
    never answer. Futures get a result (not a cancel) so the waiting code
    sees the typed error; streams get their final `end`.
    """
    for request_id, future in list(agent.pending_responses.items()):
        if not future.done():
            future.set_result(_failure(error_type, error, request_id=request_id))
    for queue in list(agent.pending_streams.values()):
        queue.put_nowait({
            "type": "end", "success": False, "error_type": error_type,
            "error": error, "exit_code": -1, "stderr": "",
        })
    agent.pending_responses.clear()
    agent.pending_streams.clear()


@dataclass
class RegisteredAgent:
    """A registered remote agent (laptop/desktop)."""
    device_id: str
    hostname: str
    platform: str
    registered_at: str
    last_heartbeat: Optional[str] = None
    websocket: Any = None
    status: str = "online"
    metadata: Dict = field(default_factory=dict)
    session_token: str = ""
    hmac_secret: str = ""
    # Negotiated at `register`. `capabilities` is the set of message types
    # this agent declared — the Backend sends it nothing else.
    protocol_version: int = protocol.PROTOCOL_VERSION
    agent_version: str = "unknown"
    capabilities: frozenset[str] = field(default_factory=frozenset)
    # Store pending command responses
    pending_responses: Dict[str, asyncio.Future] = field(default_factory=dict)
    # Store pending stream queues for execute_stream
    pending_streams: Dict[str, asyncio.Queue] = field(default_factory=dict)

    def supports(self, message_type: object) -> bool:
        """True when the agent declared `message_type` at registration."""
        return message_type in self.capabilities

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "hostname": self.hostname,
            "platform": self.platform,
            "status": self.status,
            "registered_at": self.registered_at,
            "last_heartbeat": self.last_heartbeat,
            "metadata": self.metadata,
            "protocol_version": self.protocol_version,
            "agent_version": self.agent_version,
            "capabilities": sorted(self.capabilities),
        }


class AgentRegistry:
    """Registry of all connected remote agents."""

    def __init__(self):
        self.agents: Dict[str, RegisteredAgent] = {}

    async def register_agent(
        self,
        device_id: str,
        hostname: str,
        platform: str,
        websocket,
        *,
        protocol_version: int,
        agent_version: str,
        capabilities: Iterable[str],
    ) -> RegisteredAgent:
        """Register an agent that has already negotiated (see
        `protocol.parse_registration`): its version and the message types it
        declared are stored as given, and from here on the Backend sends it
        nothing else. Async because superseding the previous connection closes
        its socket.
        """
        did = normalize_agent_device_id(device_id)

        # A new connection for the same device supersedes the old one: its
        # waiters are answered now and its socket closed. The old handler
        # then sees the disconnect and leaves — it must not unregister the
        # new agent, which it checks by socket identity.
        old_agent = self.agents.get(did)
        if old_agent is not None:
            logger.info(f"Agent {did} re-registered: closing its previous connection")
            _settle_waiters(
                old_agent,
                protocol.AGENT_REPLACED,
                f"Agent {did} re-registered; this request belonged to its previous "
                "session and was abandoned. Retry on the new session.",
            )
            await _close_quietly(old_agent.websocket)

        import secrets
        from jarvis.security.hmac_auth import generate_shared_secret

        token = secrets.token_hex(32)
        hmac_secret = generate_shared_secret()
        agent = RegisteredAgent(
            device_id=did,
            hostname=hostname,
            platform=platform,
            registered_at=datetime.now(timezone.utc).isoformat(),
            websocket=websocket,
            status="online",
            session_token=token,
            hmac_secret=hmac_secret,
            protocol_version=protocol_version,
            agent_version=agent_version,
            capabilities=frozenset(capabilities),
        )
        self.agents[did] = agent
        logger.info(f"Agent registered: {hostname} ({did}) on {platform}")
        return agent

    def get_agent(self, device_id: str) -> Optional[RegisteredAgent]:
        did = normalize_agent_device_id(device_id)
        return self.agents.get(did)

    def list_agents(self) -> list:
        return list(self.agents.values())

    def unregister_agent(self, device_id: str) -> bool:
        did = normalize_agent_device_id(device_id)
        if did in self.agents:
            agent = self.agents[did]
            _settle_waiters(
                agent, protocol.AGENT_DISCONNECTED,
                f"Agent {did} disconnected before answering this request.",
            )
            del self.agents[did]
            logger.info(f"Agent unregistered: {did}")
            return True
        return False

    def update_heartbeat(self, device_id: str) -> bool:
        agent = self.get_agent(device_id)
        if agent:
            agent.last_heartbeat = datetime.now(timezone.utc).isoformat()
            return True
        return False

    @staticmethod
    def _refusal(agent: RegisteredAgent, message_type: Any) -> Optional[dict]:
        """Why the Backend will not send `message_type` to this agent, or None.

        The capability gate. Refusing here turns "the laptop ignores a
        message it never learned" from a full wait timeout into an immediate
        typed error.
        """
        if message_type is None:
            return _failure(
                protocol.INVALID_REQUEST, "payload must include a 'type'"
            )
        if not agent.supports(message_type):
            declared = ", ".join(sorted(agent.capabilities)) or "nothing"
            return _failure(
                protocol.UNSUPPORTED_CAPABILITY,
                f"Agent {agent.device_id} does not handle '{message_type}' "
                f"(agent {agent.agent_version}, protocol {agent.protocol_version}; "
                f"declared: {declared})",
                message_type=message_type,
            )
        return None

    async def ping_agent(self, device_id: str) -> bool:
        """Application-level liveness ping; the agent's pong refreshes the
        heartbeat. A failed socket send marks the agent offline immediately."""
        agent = self.get_agent(device_id)
        if not agent:
            return False
        refusal = self._refusal(agent, "ping")
        if refusal:
            logger.warning("%s", refusal["error"])
            return False
        try:
            await agent.websocket.send_text(json.dumps({
                "type": "ping",
                "session_token": agent.session_token,
            }))
            return True
        except Exception as e:
            logger.info("Ping to agent %s failed (%s) — marking offline", device_id, e)
            agent.status = "offline"
            return False

    async def ping_all(self) -> int:
        """Ping every registered agent; returns how many pings went out."""
        sent = 0
        for did in list(self.agents.keys()):
            if await self.ping_agent(did):
                sent += 1
        return sent

    def sweep_stale_agents(self, max_silence_seconds: int = 120) -> list[str]:
        """
        Mark agents whose last heartbeat is too old as offline.

        Without this, a half-dead socket (NAT timeout, laptop vanished) keeps
        status='online' forever and every request burns its full wait timeout.
        Offline agents fail fast with the _offline sentinel instead.
        """
        now = datetime.now(timezone.utc)
        stale: list[str] = []
        for did, agent in list(self.agents.items()):
            reference = agent.last_heartbeat or agent.registered_at
            try:
                ref_dt = datetime.fromisoformat(reference)
            except (TypeError, ValueError):
                continue
            if (now - ref_dt).total_seconds() > max_silence_seconds:
                agent.status = "offline"
                stale.append(did)
        if stale:
            logger.info("Marked stale agents offline: %s", ", ".join(stale))
        return stale

    def handle_agent_response(self, device_id: str, response):
        """Handle a response from an agent (called by websocket handler)."""
        # Handle case where response is a string instead of dict
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except json.JSONDecodeError:
                logger.error(f"Invalid JSON response from agent: {response}")
                return

        agent = self.get_agent(device_id)
        if not agent:
            return

        request_id = response.get("request_id")
        if request_id and request_id in agent.pending_responses:
            future = agent.pending_responses.pop(request_id)
            if not future.done():
                future.set_result(response)

    async def send_agent_request(
        self,
        device_id: str,
        payload: dict,
        wait_timeout: Optional[int] = None,
    ) -> dict:
        """
        Send a typed WebSocket message to an agent and wait for the matching response.

        payload must include \"type\". request_id is assigned here — do not pass it.
        """
        agent = self.get_agent(device_id)
        if not agent:
            return _failure(protocol.AGENT_NOT_FOUND, f"Agent {device_id} not found", _offline=True)

        if agent.status != "online":
            return _failure(protocol.AGENT_OFFLINE, f"Agent is {agent.status}", _offline=True)

        # Capability gate: never put a message on the wire the agent did not
        # declare. Checked after the offline checks so an offline laptop is
        # still reported as offline.
        refusal = self._refusal(agent, payload.get("type"))
        if refusal:
            return refusal

        msg_type = payload.get("type")
        if wait_timeout is None:
            if msg_type == "execute":
                wait_timeout = int(payload.get("timeout", 60)) + 10
            else:
                wait_timeout = 120

        try:
            req_id = str(uuid.uuid4())[:12]
            loop = asyncio.get_event_loop()
            response_future = loop.create_future()

            if not isinstance(agent.pending_responses, dict):
                logger.error("agent.pending_responses is not a dict: %s", type(agent.pending_responses))
                agent.pending_responses = {}

            agent.pending_responses[req_id] = response_future

            message = {**payload, "request_id": req_id, "session_token": agent.session_token}
            await agent.websocket.send_text(json.dumps(message))

            try:
                response = await asyncio.wait_for(response_future, timeout=wait_timeout)
                self.update_heartbeat(device_id)

                if isinstance(response, str):
                    try:
                        response = json.loads(response)
                    except json.JSONDecodeError:
                        return _failure(protocol.INVALID_RESPONSE, f"Invalid JSON response: {response}")

                if not isinstance(response, dict):
                    return _failure(protocol.INVALID_RESPONSE, f"Invalid response type: {type(response)}")

                if "success" not in response:
                    response["success"] = response.get("type") != "error"

                return response
            except asyncio.TimeoutError:
                agent.pending_responses.pop(req_id, None)
                return _failure(protocol.AGENT_TIMEOUT, f"Agent request timeout after {wait_timeout}s")

        except Exception as e:
            logger.error("Error sending message to agent: %s", e)
            import traceback
            logger.error(traceback.format_exc())
            return _failure(protocol.SEND_FAILED, str(e))

    async def send_command_to_agent(
        self,
        device_id: str,
        command: str,
        timeout: int = 60,
        cwd: Optional[str] = None,
    ) -> dict:
        """Send a shell command to an agent and wait for response.

        `cwd` is sent only when given, so an agent that never asked for one
        sees exactly the frame it always did.
        """
        logger.info(f"AUDIT LOG | Target: {device_id} | Command: {command}")
        bad_cwd = protocol.cwd_error(cwd)
        if bad_cwd:
            return {**bad_cwd, "stdout": "", "stderr": "", "exit_code": -1}

        payload = {"type": "execute", "command": command, "timeout": timeout}
        if cwd is not None:
            payload["cwd"] = cwd
        response = await self.send_agent_request(device_id, payload, wait_timeout=timeout + 10)

        if not isinstance(response, dict):
            return {
                "success": False,
                "error": f"Invalid response type: {type(response)}",
                "stdout": "",
                "stderr": "",
                "exit_code": -1,
            }

        if not response.get("success") and "exit_code" not in response:
            # Refused on this side (offline, undeclared type, superseded) or
            # an agent `error` frame: no process ran, so there is no output.
            # Keep the execute result shape callers expect, typed error and all.
            unavailable = {"_offline": True} if response.get("_offline") else {}
            return {
                "success": False,
                "error_type": response.get("error_type"),
                "error": response.get("error", "Agent unavailable"),
                "stdout": "",
                "stderr": "",
                "exit_code": -1,
                **unavailable,
            }

        if "success" not in response:
            response["success"] = response.get("type") != "error"

        return response

    def handle_stream_message(self, device_id: str, message: dict):
        """Route a stream_chunk or stream_end message to the appropriate queue."""
        did = normalize_agent_device_id(device_id)
        agent = self.get_agent(did)
        if not agent:
            return

        request_id = message.get("request_id")
        if not request_id or request_id not in agent.pending_streams:
            return

        queue = agent.pending_streams[request_id]
        msg_type = message.get("type")

        if msg_type == "stream_chunk":
            queue.put_nowait({"type": "chunk", "data": message.get("data", "")})
        elif msg_type == "stream_end":
            queue.put_nowait({
                "type": "end",
                "success": message.get("success", False),
                "stderr": message.get("stderr", ""),
                "error": message.get("error"),
                "exit_code": message.get("exit_code", -1),
            })

    async def stream_command_from_agent(
        self,
        device_id: str,
        command: str,
        timeout: int = 300,
        cwd: Optional[str] = None,
    ):
        """
        Send a streaming execute command and yield stdout lines as they arrive.

        Yields dicts: {"type": "chunk", "data": "line..."} or {"type": "end", ...}
        """
        bad_cwd = protocol.cwd_error(cwd)
        if bad_cwd:
            yield {"type": "end", "success": False, "error_type": bad_cwd["error_type"],
                   "error": bad_cwd["error"], "exit_code": -1, "stderr": ""}
            return

        did = normalize_agent_device_id(device_id)
        agent = self.get_agent(did)
        if not agent:
            yield {"type": "end", "success": False, "error_type": protocol.AGENT_NOT_FOUND,
                   "error": "Agent not found", "exit_code": -1, "stderr": ""}
            return

        if agent.status != "online":
            yield {"type": "end", "success": False, "error_type": protocol.AGENT_OFFLINE,
                   "error": f"Agent is {agent.status}", "exit_code": -1, "stderr": ""}
            return

        refusal = self._refusal(agent, "execute_stream")
        if refusal:
            yield {"type": "end", "success": False, "error_type": refusal["error_type"],
                   "error": refusal["error"], "exit_code": -1, "stderr": ""}
            return

        req_id = str(uuid.uuid4())[:12]
        queue = asyncio.Queue()
        agent.pending_streams[req_id] = queue

        try:
            message = {
                "type": "execute_stream",
                "command": command,
                "timeout": timeout,
                "request_id": req_id,
                "session_token": agent.session_token,
            }
            if cwd is not None:
                message["cwd"] = cwd
            await agent.websocket.send_text(json.dumps(message))

            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    yield {"type": "end", "success": False, "error_type": protocol.AGENT_TIMEOUT,
                           "error": f"Stream timeout after {timeout}s", "exit_code": -1, "stderr": ""}
                    return

                yield item
                if item.get("type") == "end":
                    return
        finally:
            agent.pending_streams.pop(req_id, None)


# Global instance
_registry: Optional[AgentRegistry] = None


def get_agent_registry() -> AgentRegistry:
    global _registry
    if _registry is None:
        _registry = AgentRegistry()
    return _registry


__all__ = ["RegisteredAgent", "AgentRegistry", "get_agent_registry", "normalize_agent_device_id"]
