"""
Agent Registration and Connection Management.

When remote agents connect via WebSocket, they register themselves.
Phone can then communicate with these agents.

Every dispatch to an agent is gated on what it declared at `register` (its
capabilities — see `jarvis.devices.protocol`), and every failure comes back
as a value: `success: False`, a machine-readable `error_type` and a
human-readable `error`.

After `registered` the connection carries signed, sequenced frames only, in
both directions (#24). `send_frame` is the one way a frame reaches an agent's
socket — capability gate, sequence, signature, write — and `verify_inbound`
is the one way a frame from an agent is judged; what it refuses is dropped
and counted here, so no handler ever sees an unsigned, tampered, replayed or
clock-skewed frame.
"""

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Dict, Iterable, Optional, Any, Sequence
from dataclasses import dataclass, field

from jarvis.config import get_settings
from jarvis.core.constants import DEFAULT_COMMAND_TIMEOUT, DEFAULT_STREAM_TIMEOUT
from jarvis.core.identifiers import normalize_device_id
from jarvis.core.logging import get_logger
from jarvis.devices import protocol
from jarvis.security import hmac_auth
from jarvis.security.command_policy import assess_agent_argv
from jarvis.security.redact import register_secret, unregister_secret

logger = get_logger("jarvis.devices.agent_registry")

#: How often an agent whose clock is off is told so. The notice is only ever
#: sent for a frame the agent genuinely signed, and no more often than this —
#: a laptop with a wrong clock, answering every ping with skewed frames, gets
#: one notice per interval rather than one per frame.
CLOCK_SKEW_NOTICE_EVERY_SECONDS = 30.0


def _forget_secrets(agent: "RegisteredAgent") -> None:
    """An agent's session token and HMAC secret live as long as its connection.

    They were registered as known values when it connected; dropping them keeps
    the registry from growing with every reconnect.
    """
    for secret in (agent.session_token, agent.hmac_secret):
        unregister_secret(secret)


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
    # Sequence numbers for this connection, one counter per direction. Both
    # start after `registered` — the handshake frames are necessarily
    # unsigned — so the first frame in each direction is 1.
    outbound_seq: int = 0
    inbound_seq: int = 0
    #: Frames the inbound gate refused, by reason ("drop and count").
    rejected_frames: Dict[str, int] = field(default_factory=dict)
    #: Frames leave in sequence order: the number is assigned and the frame
    #: written under one lock, so two concurrent sends cannot swap.
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    #: When this agent was last told about clock skew (monotonic; never yet).
    #: The notice is small and rate-limited — one per interval, never one per
    #: frame.
    _last_clock_skew_notice: float = field(default=float("-inf"), repr=False)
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
            "rejected_frames": dict(self.rejected_frames),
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
        # Known values from here on: neither may appear in a log line, an
        # audit row or an SSE frame, whatever its shape.
        for secret in (agent.session_token, agent.hmac_secret):
            register_secret(secret)

        async with self._lock_for(did):
            old_agent = self.agents.get(did)
            if old_agent is not None:
                logger.info(f"Agent {did} re-registered: superseding its previous connection")
                _forget_secrets(old_agent)  # its per-connection secrets die with it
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
            _forget_secrets(agent)
            logger.info(f"Agent unregistered: {did}")
            return True
        return False

    def update_heartbeat(self, device_id: str) -> bool:
        agent = self.get_agent(device_id)
        if agent:
            agent.last_heartbeat = datetime.now(timezone.utc).isoformat()
            return True
        return False

    async def send_frame(self, agent: RegisteredAgent, message: dict) -> Optional[dict]:
        """The only way a frame reaches an agent's socket.

        Capability gate, sequence, signature, write — in that order, under one
        lock so that concurrent sends cannot leave out of sequence. Nothing
        this Backend sends after `registered` is unsigned; the only frames
        that bypass this function are the two handshake frames in
        `api/v1/agent_ws.py`.

        Returns None once the frame is on the wire, or the typed failure that
        kept it off. No exception escapes: a dead socket is a `send_failed`
        value. A frame whose write failed still consumes its sequence number
        — the write may have reached the agent, and a reused number would
        make the receiver refuse the next frame as a replay.
        """
        if message.get("type") != protocol.TYPED_ERROR:
            refusal = agent.refusal_for(message.get("type"))
            if refusal:
                return refusal

        async with agent._send_lock:
            agent.outbound_seq += 1
            frame = hmac_auth.sign_message(message, agent.hmac_secret, seq=agent.outbound_seq)
            try:
                await agent.websocket.send_text(json.dumps(frame))
            except Exception as e:
                logger.info("Could not send %s to agent %s: %s", message.get("type"), agent.device_id, e)
                return protocol.failure(
                    protocol.SEND_FAILED,
                    f"Could not send {message.get('type')} to agent {agent.device_id}: {e}",
                )
        return None

    async def verify_inbound(self, agent: RegisteredAgent, raw: object) -> hmac_auth.FrameVerdict:
        """The inbound gate: one frame from `agent`, judged, counted and —
        when refused — dropped here, so no handler ever sees it.

        Returns the verdict; `FrameAccepted.message` is the frame to
        dispatch. The frame's authenticity, sequence and timestamp are judged
        by `hmac_auth.verify_frame`; this adds what a pure function cannot:
        the count of what was refused, the connection's sequence counter
        (moved only by an accepted frame), and what clock skew means for the
        requests the skewed frame claimed to answer — see `_report_clock_skew`.
        """
        try:
            frame = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            frame = None
        verdict = hmac_auth.verify_frame(
            frame, agent.hmac_secret,
            last_seq=agent.inbound_seq, require_signature=get_settings().hmac_strict,
        )
        if isinstance(verdict, hmac_auth.FrameAccepted):
            if verdict.seq is not None:
                agent.inbound_seq = verdict.seq
            return verdict

        reason = agent.rejected_frames.get(verdict.reason, 0) + 1
        agent.rejected_frames[verdict.reason] = reason
        logger.warning(
            "Dropped %s frame from agent %s (%s): %s [%d this connection]",
            verdict.reason, agent.device_id,
            (verdict.message or {}).get("type"), verdict.detail, reason,
        )
        if verdict.reason == hmac_auth.CLOCK_SKEW:
            await self._report_clock_skew(agent, verdict)
        return verdict

    async def _report_clock_skew(self, agent: RegisteredAgent, verdict: hmac_auth.FrameRejected) -> None:
        """A genuine frame with a wrong clock. Every frame from this agent
        will be refused until the clock is synced, so the request this one
        claimed to answer can never complete: fail it now with a typed
        `clock_skew` rather than let it time out. Then tell the agent — once
        per interval."""
        message = verdict.message or {}
        offset = int(round(verdict.clock_offset or 0))
        error = (
            f"Agent {agent.device_id} clock is {abs(offset)} s "
            f"{'ahead of' if offset > 0 else 'behind'} the server's; sync the laptop's clock "
            "(Windows: w32tm /resync)."
        )
        request_id = message.get("request_id")
        # Settled on this connection's own waiters, not via a registry lookup:
        # the frame arrived here, and a superseded agent's are already settled.
        future = agent.pending_responses.pop(request_id, None)
        if future is not None and not future.done():
            future.set_result(protocol.failure(protocol.CLOCK_SKEW, error, request_id=request_id))
        queue = agent.pending_streams.get(request_id)
        if queue is not None:
            queue.put_nowait(protocol.stream_end(protocol.CLOCK_SKEW, error))

        now = time.monotonic()
        if now - agent._last_clock_skew_notice < CLOCK_SKEW_NOTICE_EVERY_SECONDS:
            return
        agent._last_clock_skew_notice = now
        notice = {
            "type": protocol.TYPED_ERROR,
            "error_type": protocol.CLOCK_SKEW,
            "error": error,
            "server_time": int(time.time()),
            "clock_offset_seconds": offset,
        }
        if request_id:
            notice["request_id"] = request_id
        await self.send_frame(agent, notice)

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
        failure = await self.send_frame(agent, {"type": "ping", "session_token": agent.session_token})
        if failure:
            logger.info("Ping to agent %s failed (%s) — marking offline", device_id, failure["error"])
            agent.status = "offline"
            return False
        return True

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

        Never a command: `execute` and `execute_stream` are built by
        `_command_frame`, where the command policy runs (see
        `send_argv_to_agent` / `send_command_to_agent`).
        """
        msg_type = payload.get("type")
        if isinstance(msg_type, str) and msg_type in protocol.COMMAND_TYPES:
            # Refused before any lookup, so the answer never depends on the
            # laptop's state. A command frame handed here would reach it
            # unassessed — this is the way around the command policy.
            logger.warning(
                "Refused a '%s' frame handed to send_agent_request: command frames "
                "are built only by _command_frame", msg_type,
            )
            return protocol.failure(
                protocol.INVALID_REQUEST,
                f"a '{msg_type}' frame is built by the command channel "
                "(send_argv_to_agent / send_command_to_agent), where the command "
                "policy runs; it cannot be sent as a raw payload",
            )
        return await self._dispatch_request(device_id, payload, wait_timeout)

    async def _dispatch_request(
        self,
        device_id: str,
        payload: dict,
        wait_timeout: Optional[int] = None,
    ) -> dict:
        """Send one judged request and wait for its matching response — the
        body of `send_agent_request`. `_send_execute` comes here directly,
        with a frame `_command_frame` built; nothing else sends a command."""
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

        if wait_timeout is None:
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
            failure = await self.send_frame(agent, message)
            if failure:
                agent.pending_responses.pop(req_id, None)
                return failure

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

    def _command_frame(
        self,
        agent: RegisteredAgent,
        message_type: str,
        *,
        command: object = None,
        argv: object = None,
        cwd: Optional[str] = None,
        stdin: Optional[str] = None,
    ) -> tuple[Optional[dict], Optional[dict]]:
        """The frame for one command on its channel — without the timeout —
        or the typed error that keeps it off the wire. Give exactly one of
        `command` (manual terminal) and `argv` (agent channel).

        The agent channel is where the command policy meets the wire: every
        argv any sender hands over is assessed here, so nothing unassessed
        can reach a laptop. (The laptop applies the same rules again, plus
        what only it knows: its approved roots and its grants.) The manual
        terminal is the user's own line and travels as typed.

        `argv` and `command` name two different channels; a call that hands
        over both is refused — neither wins by being checked first.
        """
        if argv is not None and command is not None:
            return None, protocol.failure(
                protocol.INVALID_REQUEST,
                "a command frame carries either argv (agent) or command (human), not both",
            )
        if argv is not None:
            if not isinstance(argv, (list, tuple)):
                return None, protocol.failure(
                    protocol.INVALID_REQUEST,
                    "an agent-channel command is an argv (a JSON array of strings); a shell "
                    "string goes through assess_agent_command first",
                )
            bad_cwd = protocol.cwd_error(cwd)
            if bad_cwd:
                return None, bad_cwd
            bad_stdin = protocol.stdin_error(stdin)
            if bad_stdin:
                return None, bad_stdin
            plat = str(getattr(agent, "platform", "") or "").lower()
            platform = "posix" if plat and not plat.startswith("win") else "windows"
            decision, _ = assess_agent_argv(argv, platform, cwd=cwd)
            if not decision.allowed:
                from jarvis.security.audit import audit_log

                audit_log(
                    "agent_command_blocked",
                    pairing_code=agent.device_id,
                    detail={"argv": list(argv)[:32], "reason": decision.reason},
                    success=False,
                )
                return None, protocol.failure(
                    protocol.REJECTED_COMMAND, decision.reason or "Command not allowed",
                )
            frame: dict = {"type": message_type, "argv": list(argv), "origin": protocol.ORIGIN_AGENT}
            if stdin is not None:
                frame["stdin"] = stdin
        else:
            if not isinstance(command, str) or not command.strip():
                return None, protocol.failure(
                    protocol.INVALID_REQUEST,
                    "the manual terminal sends a command string (origin: human); "
                    "an agent-channel command goes through send_argv_to_agent",
                )
            bad_cwd = protocol.cwd_error(cwd)
            if bad_cwd:
                return None, bad_cwd
            frame = {"type": message_type, "command": command, "origin": protocol.ORIGIN_HUMAN}
        if cwd is not None:
            frame["cwd"] = cwd
        return frame, None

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

    async def _send_execute(self, device_id: str, timeout: int, **channel) -> dict:
        """Judge and send one `execute` frame, wait for its result, and
        shape the answer: a result carries stdout/stderr/exit_code even when
        nothing ran. `channel` is `argv=…` (+ `stdin=…`) or `command=…`,
        plus `cwd=…`."""
        timeout = protocol.clamp_timeout(timeout, DEFAULT_COMMAND_TIMEOUT)
        agent = self.get_agent(device_id)
        unavailable = self._unavailable(agent, device_id)
        if unavailable:
            return _no_process_result(unavailable)
        frame, refusal = self._command_frame(agent, "execute", **channel)
        if refusal:
            return _no_process_result(refusal)
        self._log_command(device_id, frame)
        response = await self._dispatch_request(
            device_id, {**frame, "timeout": timeout}, wait_timeout=timeout + 10,
        )
        return self._execute_result(response)

    @staticmethod
    def _log_command(device_id: str, frame: dict) -> None:
        """The server-side evidence that a command was sent, whole — the
        command is the evidence, and the logging filter masks whatever
        credential it carries (#53). The manual terminal's line is the
        long-standing one; the agent channel names its origin."""
        if "argv" in frame:
            logger.info(
                "AUDIT LOG | Target: %s | Command [%s]: %s",
                device_id, frame["origin"], " ".join(frame["argv"]),
            )
        else:
            logger.info("AUDIT LOG | Target: %s | Command: %s", device_id, frame["command"])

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
        return await self._send_execute(device_id, timeout, argv=argv, cwd=cwd, stdin=stdin)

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
        return await self._send_execute(device_id, timeout, command=command, cwd=cwd)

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

    async def _stream_execute(
        self, device_id: str, timeout: int, default_timeout: int, **channel
    ):
        """Judge and send one `execute_stream` frame, then yield what the
        laptop sends back. A command refused before it runs ends the stream
        in one typed error. `channel` as for `_send_execute`."""
        timeout = protocol.clamp_timeout(timeout, default_timeout)
        agent = self.get_agent(device_id)
        unavailable = self._unavailable(agent, device_id)
        if unavailable:
            yield protocol.stream_end(unavailable["error_type"], unavailable["error"])
            return
        # Capability gate: a stream to an agent that did not declare
        # execute_stream ends here, typed, instead of on a silent socket.
        refusal = agent.refusal_for("execute_stream")
        if refusal:
            yield protocol.stream_end(refusal["error_type"], refusal["error"])
            return
        frame, refusal = self._command_frame(agent, "execute_stream", **channel)
        if refusal:
            yield protocol.stream_end(refusal["error_type"], refusal["error"])
            return

        req_id = str(uuid.uuid4())[:12]
        queue: asyncio.Queue = asyncio.Queue()
        agent.pending_streams[req_id] = queue
        try:
            # The one signed, sequenced send path (#55): never a raw write.
            message = {**frame, "timeout": timeout, "request_id": req_id,
                       "session_token": agent.session_token}
            failure = await self.send_frame(agent, message)
            if failure:
                yield protocol.stream_end(failure["error_type"], failure["error"])
                return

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
        Same rules as `send_argv_to_agent`.

        Yields dicts: {"type": "chunk", "data": "line..."} or {"type": "end", ...}
        """
        async for item in self._stream_execute(
            device_id, timeout, DEFAULT_STREAM_TIMEOUT, argv=argv, cwd=cwd, stdin=stdin,
        ):
            yield item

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
        async for item in self._stream_execute(
            device_id, timeout, DEFAULT_STREAM_TIMEOUT, command=command, cwd=cwd,
        ):
            yield item


# Global instance
_registry: Optional[AgentRegistry] = None


def get_agent_registry() -> AgentRegistry:
    global _registry
    if _registry is None:
        _registry = AgentRegistry()
    return _registry


__all__ = ["RegisteredAgent", "AgentRegistry", "get_agent_registry", "normalize_agent_device_id"]
