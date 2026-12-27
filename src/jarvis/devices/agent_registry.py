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
from typing import Dict, Iterable, Optional, Any, Sequence
from dataclasses import dataclass, field

from jarvis.core.constants import DEFAULT_COMMAND_TIMEOUT, DEFAULT_STREAM_TIMEOUT
from jarvis.core.identifiers import normalize_device_id
from jarvis.core.logging import get_logger
from jarvis.devices import protocol
from jarvis.security.command_policy import assess_agent_argv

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


def _no_process_result(failure: dict) -> dict:
    """A failure in the shape callers of execute expect: no process ran, so
    there is no output. The typed error is kept. The `_offline` sentinel is
    not: it is how `send_agent_request` flags an unavailable laptop to the
    routes, and it is not part of a result the phone ever sees."""
    public = {key: value for key, value in failure.items() if key != "_offline"}
    return {**public, "stdout": "", "stderr": "", "exit_code": -1}


async def _close_quietly(websocket: Any) -> None:
    try:
        await websocket.close()
    except Exception as e:
        logger.debug("Could not close an agent socket: %s", e)


# Superseded sockets being closed in the background. Kept referenced so the
# tasks are not garbage-collected mid-handshake.
_closing_sockets: set = set()


def _close_in_background(websocket: Any) -> None:
    """Start closing a superseded socket without waiting for its close
    handshake: a half-dead peer never acknowledges it, and a live reconnect
    must not sit behind that wait."""
    task = asyncio.create_task(_close_quietly(websocket))
    _closing_sockets.add(task)
    task.add_done_callback(_closing_sockets.discard)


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

    def refusal_for(self, message_type: Any) -> Optional[dict]:
        """Why the Backend will not send `message_type` to this agent, or None.

        The capability gate. Refusing here turns "the laptop ignores a
        message it never learned" from a full wait timeout into an immediate
        typed error.
        """
        if message_type is None:
            return protocol.failure(
                protocol.INVALID_REQUEST, "payload must include a 'type'"
            )
        if not self.supports(message_type):
            declared = ", ".join(sorted(self.capabilities)) or "nothing"
            return protocol.failure(
                protocol.UNSUPPORTED_CAPABILITY,
                f"Agent {self.device_id} does not handle '{message_type}' "
                f"(agent {self.agent_version}, protocol {self.protocol_version}; "
                f"declared: {declared})",
                message_type=message_type,
            )
        return None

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


def _settle_waiters(agent: RegisteredAgent, error_type: str, error: str) -> None:
    """Answer everything waiting on `agent` with one typed error.

    Used when the connection a waiter is talking to is gone for good: the
    waiters would otherwise sit out their full timeout on a socket that can
    never answer. Futures get a result (not a cancel) so the waiting code
    sees the typed error; streams get their final `end`.
    """
    for request_id, future in list(agent.pending_responses.items()):
        if not future.done():
            future.set_result(protocol.failure(error_type, error, request_id=request_id))
    for queue in list(agent.pending_streams.values()):
        queue.put_nowait(protocol.stream_end(error_type, error))
    agent.pending_responses.clear()
    agent.pending_streams.clear()


class AgentRegistry:
    """Registry of all connected remote agents."""

    def __init__(self):
        self.agents: Dict[str, RegisteredAgent] = {}
        # One lock per device. Two connections registering at once must not
        # interleave, or the registry could end up on an abandoned socket.
        self._registration_locks: Dict[str, asyncio.Lock] = {}

    def _lock_for(self, did: str) -> asyncio.Lock:
        lock = self._registration_locks.get(did)
        if lock is None:
            lock = self._registration_locks[did] = asyncio.Lock()
        return lock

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
        nothing else.

        A connection for a device that is already registered supersedes it:
        the previous waiters are settled and the entry swapped in one
        synchronous step, and only then is the old socket closed — in the
        background, so a peer that never answers cannot delay the new one.
        """
        did = normalize_agent_device_id(device_id)

        import secrets
        from jarvis.security.hmac_auth import generate_shared_secret

        agent = RegisteredAgent(
            device_id=did,
            hostname=hostname,
            platform=platform,
            registered_at=datetime.now(timezone.utc).isoformat(),
            websocket=websocket,
            status="online",
            session_token=secrets.token_hex(32),
            hmac_secret=generate_shared_secret(),
            protocol_version=protocol_version,
            agent_version=agent_version,
            capabilities=frozenset(capabilities),
        )

        async with self._lock_for(did):
            old_agent = self.agents.get(did)
            if old_agent is not None:
                logger.info(f"Agent {did} re-registered: superseding its previous connection")
                _settle_waiters(
                    old_agent,
                    protocol.AGENT_REPLACED,
                    f"Agent {did} re-registered; this request belonged to its previous "
                    "session and was abandoned. Retry on the new session.",
                )
            # No `await` between settling the old waiters and this swap: a
            # request raised meanwhile can only land on the new agent or be
            # settled above — never parked on the abandoned one.
            self.agents[did] = agent

        if old_agent is not None:
            # The old handler sees the disconnect and leaves. It must not
            # unregister the new agent, which it checks by socket identity.
            _close_in_background(old_agent.websocket)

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

    async def ping_agent(self, device_id: str) -> bool:
        """Application-level liveness ping; the agent's pong refreshes the
        heartbeat. A failed socket send marks the agent offline immediately."""
        agent = self.get_agent(device_id)
        if not agent:
            return False
        refusal = agent.refusal_for("ping")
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
            return protocol.failure(protocol.AGENT_NOT_FOUND, f"Agent {device_id} not found", _offline=True)

        if agent.status != "online":
            return protocol.failure(protocol.AGENT_OFFLINE, f"Agent is {agent.status}", _offline=True)

        # Capability gate: never put a message on the wire the agent did not
        # declare. Checked after the offline checks so an offline laptop is
        # still reported as offline.
        refusal = agent.refusal_for(payload.get("type"))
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
                        return protocol.failure(protocol.INVALID_RESPONSE, f"Invalid JSON response: {response}")

                if not isinstance(response, dict):
                    return protocol.failure(protocol.INVALID_RESPONSE, f"Invalid response type: {type(response)}")

                if "success" not in response:
                    response["success"] = response.get("type") != "error"

                return response
            except asyncio.TimeoutError:
                agent.pending_responses.pop(req_id, None)
                return protocol.failure(protocol.AGENT_TIMEOUT, f"Agent request timeout after {wait_timeout}s")

        except Exception as e:
            logger.error("Error sending message to agent: %s", e)
            import traceback
            logger.error(traceback.format_exc())
            return protocol.failure(protocol.SEND_FAILED, str(e))

    # ── Commands ───────────────────────────────────────────────────────────
    # Two channels, two shapes, one rule each (#25):
    #
    #   send_argv_to_agent      origin "agent"  — an argv the command policy
    #                                           allows, run on the laptop with
    #                                           no shell inside an approved root
    #   send_command_to_agent   origin "human"  — the phone user's own shell
    #                                           line, typed in the manual
    #                                           terminal, kept as typed
    #
    # The Laptop Agent refuses a frame that mixes the two (a string on the
    # agent channel, argv on the manual terminal, no origin at all).

    def _unavailable(self, agent: Optional[RegisteredAgent], device_id: str) -> dict:
        """The typed offline/not-found answer, or an empty dict when the
        laptop can be sent to."""
        if not agent:
            return protocol.failure(protocol.AGENT_NOT_FOUND, f"Agent {device_id} not found", _offline=True)
        if agent.status != "online":
            return protocol.failure(protocol.AGENT_OFFLINE, f"Agent is {agent.status}", _offline=True)
        return {}

    def _command_policy_refusal(
        self, agent: RegisteredAgent, argv: object, cwd: Optional[str], stdin: Optional[str]
    ) -> dict:
        """Why the Backend will not put this argv on the agent channel, or {}.

        The single place the command policy meets the wire: every
        agent-channel sender goes through here, so nothing unassessed can
        reach a laptop. (The laptop applies the same rules again, plus what
        only it knows: its approved roots and its grants.)
        """
        bad_cwd = protocol.cwd_error(cwd)
        if bad_cwd:
            return bad_cwd
        bad_stdin = protocol.stdin_error(stdin)
        if bad_stdin:
            return bad_stdin
        plat = str(getattr(agent, "platform", "") or "").lower()
        platform = "posix" if plat and not plat.startswith("win") else "windows"
        decision, _ = assess_agent_argv(argv, platform, cwd=cwd)
        if not decision.allowed:
            from jarvis.security.audit import audit_log

            audit_log(
                "agent_command_blocked",
                pairing_code=agent.device_id,
                detail={"argv": list(argv)[:32] if isinstance(argv, (list, tuple)) else None,
                        "reason": decision.reason},
                success=False,
            )
            return protocol.failure(protocol.REJECTED_COMMAND, decision.reason or "Command not allowed")
        return {}

    @staticmethod
    def _execute_result(response: dict) -> dict:
        if not response.get("success") and "exit_code" not in response:
            # Refused on this side (offline, undeclared type, policy,
            # superseded) or an agent `error` frame: no process ran, so
            # there is no output.
            return _no_process_result(response)
        if "success" not in response:
            response["success"] = response.get("type") != "error"
        return response

    async def send_argv_to_agent(
        self,
        device_id: str,
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        stdin: Optional[str] = None,
        timeout: int = DEFAULT_COMMAND_TIMEOUT,
    ) -> dict:
        """Agent channel: run an allow-listed argv on the laptop, no shell.

        `argv` must already be an argv — a sender that has a command STRING
        from the model goes through `assess_agent_command` first (see
        run_paired_command). `cwd` is sent only when given: the laptop
        answers `workspace_not_approved` for an agent-channel command with
        none, since it must run inside an approved root. `stdin` is free
        text for the program (a prompt, a message body) — the way text that
        may hold shell syntax reaches a CLI without being parsed as any.
        """
        timeout = protocol.clamp_timeout(timeout, DEFAULT_COMMAND_TIMEOUT)
        agent = self.get_agent(device_id)
        unavailable = self._unavailable(agent, device_id)
        if unavailable:
            return _no_process_result(unavailable)
        if not isinstance(argv, (list, tuple)):
            return _no_process_result(protocol.failure(
                protocol.INVALID_REQUEST,
                "an agent-channel command is an argv (a JSON array of strings); a shell "
                "string goes through assess_agent_command first",
            ))
        refusal = self._command_policy_refusal(agent, argv, cwd, stdin)
        if refusal:
            return _no_process_result(refusal)

        payload: dict = {
            "type": "execute",
            "argv": list(argv),
            "origin": protocol.ORIGIN_AGENT,
            "timeout": timeout,
        }
        if cwd is not None:
            payload["cwd"] = cwd
        if stdin is not None:
            payload["stdin"] = stdin
        response = await self.send_agent_request(device_id, payload, wait_timeout=timeout + 10)
        return self._execute_result(response)

    async def send_command_to_agent(
        self,
        device_id: str,
        command: str,
        timeout: int = DEFAULT_COMMAND_TIMEOUT,
        cwd: Optional[str] = None,
    ) -> dict:
        """Manual terminal: send the phone user's own shell line, as typed.

        This is the human channel and only that — a string is never sent on
        the agent channel. The typo-guard (`assess_human_command`) is the
        route's job; the laptop then requires its `manual_terminal` grant
        and logs the command as origin: human.
        """
        timeout = protocol.clamp_timeout(timeout, DEFAULT_COMMAND_TIMEOUT)
        agent = self.get_agent(device_id)
        unavailable = self._unavailable(agent, device_id)
        if unavailable:
            return _no_process_result(unavailable)
        if not isinstance(command, str) or not command.strip():
            return _no_process_result(protocol.failure(
                protocol.INVALID_REQUEST,
                "the manual terminal sends a command string (origin: human); "
                "an agent-channel command goes through send_argv_to_agent",
            ))
        bad_cwd = protocol.cwd_error(cwd)
        if bad_cwd:
            return _no_process_result(bad_cwd)

        payload = {"type": "execute", "command": command, "origin": protocol.ORIGIN_HUMAN,
                   "timeout": timeout}
        if cwd is not None:
            payload["cwd"] = cwd
        logger.info(f"AUDIT LOG | Target: {device_id} | Command: {command[:500]}")
        response = await self.send_agent_request(device_id, payload, wait_timeout=timeout + 10)
        return self._execute_result(response)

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
                "error_type": message.get("error_type"),
                "stderr": message.get("stderr", ""),
                "error": message.get("error"),
                "exit_code": message.get("exit_code", -1),
            })

    def _stream_setup(
        self, device_id: str, message_type: str, command: object, argv: object,
        cwd: Optional[str], stdin: Optional[str], timeout: int, default_timeout: int,
    ) -> tuple[Optional[RegisteredAgent], dict, int]:
        """Everything a streaming command needs judged before the wire: is
        the laptop there, may this payload travel (policy for argv, shape
        for a string), what timeout. Returns (agent, payload, timeout); on a
        refusal the payload is the typed error to end the stream with."""
        timeout = protocol.clamp_timeout(timeout, default_timeout)
        agent = self.get_agent(device_id)
        unavailable = self._unavailable(agent, device_id)
        if unavailable:
            return None, unavailable, timeout
        # Capability gate: a stream to an agent that did not declare
        # execute_stream ends here, typed, instead of on a silent socket.
        refusal = agent.refusal_for(message_type)
        if refusal:
            return None, refusal, timeout
        if argv is not None and not isinstance(argv, (list, tuple)):
            return None, protocol.failure(
                protocol.INVALID_REQUEST, "an agent-channel command is an argv (a JSON array of strings)",
            ), timeout
        if argv is not None:
            refusal = self._command_policy_refusal(agent, argv, cwd, stdin)
        else:
            refusal = protocol.cwd_error(cwd) or {}
            if not refusal and (not isinstance(command, str) or not command.strip()):
                refusal = protocol.failure(
                    protocol.INVALID_REQUEST, "the manual terminal sends a command string",
                )
        if refusal:
            return None, refusal, timeout
        payload: dict = {"type": message_type, "timeout": timeout}
        if argv is not None:
            payload.update({"argv": list(argv), "origin": protocol.ORIGIN_AGENT})
            if stdin is not None:
                payload["stdin"] = stdin
        else:
            payload.update({"command": command, "origin": protocol.ORIGIN_HUMAN})
        if cwd is not None:
            payload["cwd"] = cwd
        return agent, payload, timeout

    async def _stream(self, device_id: str, agent: RegisteredAgent, payload: dict, timeout: int):
        req_id = str(uuid.uuid4())[:12]
        queue: asyncio.Queue = asyncio.Queue()
        agent.pending_streams[req_id] = queue
        try:
            message = {**payload, "request_id": req_id, "session_token": agent.session_token}
            await agent.websocket.send_text(json.dumps(message))

            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    yield protocol.stream_end(
                        protocol.AGENT_TIMEOUT, f"Stream timeout after {timeout}s"
                    )
                    return

                yield item
                if item.get("type") == "end":
                    return
        finally:
            agent.pending_streams.pop(req_id, None)

    async def stream_command_from_agent(
        self,
        device_id: str,
        command: str,
        timeout: int = DEFAULT_STREAM_TIMEOUT,
        cwd: Optional[str] = None,
    ):
        """Manual terminal, streaming: the phone user's own shell line.

        Yields dicts: {"type": "chunk", "data": "line..."} or {"type": "end", ...}
        """
        agent, payload, timeout = self._stream_setup(
            device_id, "execute_stream", command, None, cwd, None, timeout, DEFAULT_STREAM_TIMEOUT,
        )
        if agent is None:
            yield protocol.stream_end(payload.get("error_type", protocol.INVALID_REQUEST),
                                      payload.get("error", "Command not sent"))
            return
        async for item in self._stream(device_id, agent, payload, timeout):
            yield item

    async def stream_argv_to_agent(
        self,
        device_id: str,
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        stdin: Optional[str] = None,
        timeout: int = DEFAULT_STREAM_TIMEOUT,
    ):
        """Agent channel, streaming: an allow-listed argv, no shell — for a
        long-running program whose output the phone reads as it arrives.
        Same rules as `send_argv_to_agent`; the stream ends in one typed
        error when the command is refused before it runs."""
        agent, payload, timeout = self._stream_setup(
            device_id, "execute_stream", None, argv, cwd, stdin, timeout, DEFAULT_STREAM_TIMEOUT,
        )
        if agent is None:
            yield protocol.stream_end(payload.get("error_type", protocol.INVALID_REQUEST),
                                      payload.get("error", "Command not sent"))
            return
        async for item in self._stream(device_id, agent, payload, timeout):
            yield item


# Global instance
_registry: Optional[AgentRegistry] = None


def get_agent_registry() -> AgentRegistry:
    global _registry
    if _registry is None:
        _registry = AgentRegistry()
    return _registry


__all__ = ["RegisteredAgent", "AgentRegistry", "get_agent_registry", "normalize_agent_device_id"]
