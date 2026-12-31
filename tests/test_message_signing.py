"""
Signed, sequenced frames (#24): after `register` every frame in both directions
carries an HMAC signature and a per-direction sequence number, the Laptop Agent
dedupes request ids, refuses clear-text remote transports and stops putting its
Admin key in a URL, and clock skew is a typed error instead of a timeout.

Seams (pre-agreed in the ticket):
  * `hmac_auth` sign/verify + sequence
  * the server's inbound gate — fake signed frames over the test client
  * the agent's inbound check, dedupe ledger and URL policy — the agent script
    imported as a standalone module
"""

import ast
import asyncio
import json
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from jarvis.security import hmac_auth
from tests.repo_tree import REPO_ROOT, tracked_files
from tests.test_phase1_reliability import load_agent_module
from tests.wire import SigningPeer, next_frame, signed

# Fakes, assembled from parts: gitleaks scans this tree, and a
# `…_SECRET = "<mixed-case>"` literal is what its generic rule looks for
# (see tests/redaction_fixtures.py).
SECRET = "a-per-" + "session-secret-0f0f0f0f"


# ─────────────────────────────────────────────────────────────────────────────
# hmac_auth: sign, verify, sequence
# ─────────────────────────────────────────────────────────────────────────────


def _signed(payload: dict, seq: int, *, secret: str = SECRET, timestamp: int | None = None) -> dict:
    """A frame exactly as the Backend's own signer builds it — `seq` is
    required here as it is there. A frame without one is `tests.wire.signed`
    with `seq=None`."""
    return hmac_auth.sign_message(payload, secret, seq=seq, timestamp=timestamp)


class TestSignAndVerify:
    def test_a_signed_frame_carries_signature_timestamp_and_sequence(self):
        frame = _signed({"type": "execute", "command": "echo hi"}, seq=7)

        assert frame["seq"] == 7
        assert frame["type"] == "execute" and frame["command"] == "echo hi"
        assert isinstance(frame["_hmac_signature"], str) and len(frame["_hmac_signature"]) == 64
        assert abs(int(frame["_hmac_timestamp"]) - time.time()) < 5

    def test_the_receiver_accepts_what_the_sender_signed(self):
        frame = _signed({"type": "execute", "command": "echo hi"}, seq=1)

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert verdict == hmac_auth.FrameAccepted(frame, 1)

    def test_verify_message_round_trips_and_names_why_a_frame_failed(self):
        """The plain helper: genuine and fresh, or a reason."""
        frame = _signed({"type": "ping"}, seq=1)
        assert hmac_auth.verify_message(frame, SECRET) == (True, None)

        tampered = {**frame, "type": "execute"}
        valid, reason = hmac_auth.verify_message(tampered, SECRET)
        assert valid is False and reason == "signature_mismatch"

        old = _signed({"type": "ping"}, seq=1, timestamp=int(time.time()) - 5 * 60)
        assert hmac_auth.verify_message(old, SECRET) == (False, "timestamp_expired")

        unsigned = {"type": "ping"}
        assert hmac_auth.verify_message(unsigned, SECRET) == (False, "missing_hmac_fields")

    def test_each_frame_gets_its_own_signature_and_a_different_secret_does_not_verify(self):
        one = _signed({"type": "ping"}, seq=1)
        two = _signed({"type": "ping"}, seq=2)

        assert one["_hmac_signature"] != two["_hmac_signature"]  # the sequence is signed too
        assert isinstance(hmac_auth.verify_frame(one, "another-sessions-secret"), hmac_auth.FrameRejected)


class TestTamperedFramesAreRejected:
    @pytest.mark.parametrize("field", ["command", "request_id", "cwd"])
    def test_a_field_changed_after_signing_is_a_bad_signature(self, field):
        frame = _signed({"type": "execute", "command": "echo hi", "request_id": "abc", "cwd": "C:/w"}, seq=1)
        frame[field] = "tampered"

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SIGNATURE

    def test_a_sequence_number_changed_after_signing_is_a_bad_signature(self):
        """The sequence is inside the signature: a replay cannot be renumbered."""
        frame = _signed({"type": "execute", "command": "echo hi"}, seq=1)
        frame["seq"] = 99

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SIGNATURE

    def test_a_signature_from_another_frame_does_not_verify(self):
        execute = _signed({"type": "execute", "command": "rm -rf /"}, seq=1)
        ping = _signed({"type": "ping"}, seq=2)
        forged = {**execute, "_hmac_signature": ping["_hmac_signature"],
                  "_hmac_timestamp": ping["_hmac_timestamp"]}

        verdict = hmac_auth.verify_frame(forged, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SIGNATURE


class TestUnsignedFramesAreRejected:
    @pytest.mark.parametrize(
        "frame",
        [
            {"type": "pong"},                                      # no HMAC fields at all
            {"type": "pong", "_hmac_signature": "x" * 64},         # a signature but no timestamp
            {"type": "pong", "_hmac_timestamp": "1700000000"},     # a timestamp but no signature
            {"type": "pong", "_hmac_signature": "", "_hmac_timestamp": "1700000000"},
        ],
        ids=["bare", "signature-only", "timestamp-only", "empty-signature"],
    )
    def test_a_frame_without_both_hmac_fields_is_unsigned(self, frame):
        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.UNSIGNED

    def test_the_signature_only_bypass_is_closed(self):
        """The old gate dropped every failed verification EXCEPT
        `missing_hmac_fields` — so a frame with a bogus signature and no
        timestamp was accepted. It is refused like any other unsigned frame."""
        frame = {"type": "result", "request_id": "r", "success": True,
                 "stdout": "spoofed", "_hmac_signature": "not-a-signature"}

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)

    def test_lenient_mode_accepts_an_unsigned_frame_and_skips_the_sequence(self):
        """`hmac_strict` off: the pre-signing behaviour. An unsigned frame is
        taken as given — its sequence number would prove nothing."""
        verdict = hmac_auth.verify_frame(
            {"type": "pong", "seq": 1}, SECRET, last_seq=0, require_signature=False
        )

        assert verdict == hmac_auth.FrameAccepted({"type": "pong", "seq": 1}, None)

    def test_lenient_mode_still_drops_a_bad_signature(self):
        frame = _signed({"type": "pong"}, seq=1)
        frame["extra"] = 1

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0, require_signature=False)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SIGNATURE


class TestSequenceIsMonotonic:
    def test_a_replayed_frame_is_refused_by_its_sequence(self):
        """The same frame twice: genuine the second time too, and refused."""
        frame = _signed({"type": "pong"}, seq=3)
        assert isinstance(hmac_auth.verify_frame(frame, SECRET, last_seq=2), hmac_auth.FrameAccepted)

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=3)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SEQUENCE

    @pytest.mark.parametrize("seq", [1, 0, -4])
    def test_a_sequence_that_does_not_advance_is_out_of_order(self, seq):
        frame = _signed({"type": "stream_chunk", "data": "x"}, seq=seq)

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=1)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SEQUENCE

    @pytest.mark.parametrize("seq", ["2", 2.0, True, None], ids=["str", "float", "bool", "null"])
    def test_a_sequence_that_is_not_an_integer_is_refused(self, seq):
        # Genuinely signed — a peer that holds the secret and numbers its frame
        # wrongly — so the refusal names the sequence, not the signature.
        # (`None` puts a null on the wire; no key at all is the case below.)
        frame = signed(SECRET, seq, "pong")

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=1)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SEQUENCE


class TestASequenceIsRequired:
    """Protocol 4 (#57): every signed frame is sequenced, with no transition
    and no setting. The acceptance #55 kept for an agent that predates
    sequencing is gone — nothing that speaks protocol 4 sends such a frame."""

    def test_a_signed_frame_with_no_sequence_is_refused_as_a_bad_sequence(self):
        """Genuine — signed with this session's secret — and still refused: it
        is what a peer that predates sequencing sends. Named a sequence fault,
        never a signature fault."""
        frame = signed(SECRET, None, "pong")

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=41)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SEQUENCE
        assert "no seq" in verdict.detail
        assert verdict.message is frame

    def test_the_backend_cannot_sign_a_frame_without_a_sequence(self):
        """The one way a frame leaves this Backend refuses to number it with
        anything but an integer: no caller can build the frame the gate
        refuses, not by accident and not by omission."""
        with pytest.raises(TypeError):
            hmac_auth.sign_message({"type": "pong"}, SECRET)  # no seq at all
        for seq in (None, "2", 2.0, True):
            with pytest.raises(TypeError):
                hmac_auth.sign_message({"type": "pong"}, SECRET, seq=seq)

    def test_the_sequence_given_by_the_caller_is_the_one_that_is_signed(self):
        """The registry's counter is the authority: a payload that arrives
        carrying a `seq` of its own leaves numbered by the counter."""
        frame = hmac_auth.sign_message({"type": "pong", "seq": 99}, SECRET, seq=1)

        assert frame["seq"] == 1
        assert isinstance(hmac_auth.verify_frame(frame, SECRET, last_seq=0), hmac_auth.FrameAccepted)

    def test_lenient_mode_still_refuses_a_signed_frame_with_no_sequence(self):
        """`hmac_strict` off waives the signature, never the sequence rule: a
        frame that IS signed and carries no `seq` is refused all the same."""
        verdict = hmac_auth.verify_frame(
            signed(SECRET, None, "pong"), SECRET, last_seq=0, require_signature=False
        )

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SEQUENCE

    def test_a_correctly_sequenced_stream_passes(self):
        """The other half of the rule: what protocol 4 sends is accepted, each
        frame judged against the one before it."""
        for seq in (1, 2, 3):
            frame = signed(SECRET, seq, "pong")

            assert hmac_auth.verify_frame(frame, SECRET, last_seq=seq - 1) == hmac_auth.FrameAccepted(frame, seq)


class TestClockSkewIsTyped:
    def test_a_genuine_frame_outside_the_window_is_clock_skew_with_the_offset(self):
        frame = _signed({"type": "result", "request_id": "r"}, seq=1, timestamp=int(time.time()) - 312)

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.CLOCK_SKEW
        assert verdict.clock_offset == pytest.approx(-312, abs=2)  # the sender is behind

    def test_the_offset_is_signed(self):
        ahead = _signed({"type": "pong"}, seq=1, timestamp=int(time.time()) + 90)
        verdict = hmac_auth.verify_frame(ahead, SECRET, last_seq=0)
        assert verdict.clock_offset == pytest.approx(90, abs=2)  # the sender is ahead

    def test_a_forged_stale_frame_is_a_bad_signature_not_clock_skew(self):
        """Only a frame the peer really signed may be reported as clock skew —
        otherwise anyone could draw the typed reply out of the receiver."""
        forged = {"type": "pong", "_hmac_timestamp": str(int(time.time()) - 600),
                  "_hmac_signature": "0" * 64, "seq": 1}

        verdict = hmac_auth.verify_frame(forged, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SIGNATURE

    def test_a_replay_is_named_a_replay_even_when_it_is_also_old(self):
        """A captured frame replayed a minute later is stale too. It is the
        sequence that identifies it, so that is the reason reported."""
        frame = _signed({"type": "result", "request_id": "r"}, seq=3, timestamp=int(time.time()) - 60)

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=3)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SEQUENCE

    def test_the_tolerance_is_configurable(self):
        frame = _signed({"type": "pong"}, seq=1, timestamp=int(time.time()) - 45)

        assert isinstance(hmac_auth.verify_frame(frame, SECRET, last_seq=0, tolerance=30),
                          hmac_auth.FrameRejected)
        assert isinstance(hmac_auth.verify_frame(frame, SECRET, last_seq=0, tolerance=60),
                          hmac_auth.FrameAccepted)


class TestVerifyFrameIsTotal:
    @pytest.mark.parametrize("frame", [None, "text", 7, 2.5, ["a"], True])
    def test_anything_that_is_not_an_object_is_refused(self, frame):
        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.UNREADABLE

    def test_an_unparseable_timestamp_cannot_be_verified(self):
        frame = _signed({"type": "pong"}, seq=1)
        frame["_hmac_timestamp"] = "yesterday"

        verdict = hmac_auth.verify_frame(frame, SECRET, last_seq=0)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SIGNATURE


# ─────────────────────────────────────────────────────────────────────────────
# Registry: the one way a frame reaches an agent
# ─────────────────────────────────────────────────────────────────────────────


class FakeSocket:
    """An agent's end of the socket: raw frames exactly as written."""

    def __init__(self, fail: bool = False):
        self.frames: list[str] = []
        self.fail = fail

    async def send_text(self, data: str):
        if self.fail:
            raise ConnectionError("socket dead")
        self.frames.append(data)

    async def close(self):
        pass

    def wire(self) -> list[dict]:
        return [json.loads(frame) for frame in self.frames]


async def _registered(device_id="SIGN001", capabilities=("ping", "execute", "file_read"), **ws_args):
    """An agent on a fresh registry, with a socket that records frames."""
    from jarvis.devices.agent_registry import AgentRegistry
    reg = AgentRegistry()
    ws = FakeSocket(**ws_args)
    agent = await reg.register_agent(
        device_id=device_id, hostname="H", platform="Windows", websocket=ws,
        protocol_version=4, agent_version="test", capabilities=capabilities,
    )
    return reg, agent, ws


def _genuine(frame: dict, agent) -> bool:
    verdict = hmac_auth.verify_frame(frame, agent.hmac_secret, last_seq=0)
    return isinstance(verdict, hmac_auth.FrameAccepted)


class TestEveryFrameIsSignedAndSequenced:
    async def test_ping_execute_and_file_read_leave_signed_in_sequence(self):
        """The three send paths — heartbeat, request, and the one behind every
        file route — all put a signed frame with the next sequence number on
        the wire."""
        reg, agent, ws = await _registered()

        assert await reg.ping_agent("SIGN001")
        # The command channel — the only way an `execute` is sent. Nothing
        # answers it here; it is cancelled once its frame is on the wire.
        pending = asyncio.ensure_future(reg.send_command_to_agent("SIGN001", "echo hi", timeout=5))
        while len(ws.frames) < 2:
            await asyncio.sleep(0)
        pending.cancel()
        await reg.send_agent_request("SIGN001", {"type": "file_read", "path": "x"}, wait_timeout=0.01)

        types_and_seqs = [(f["type"], f["seq"]) for f in ws.wire()]
        assert types_and_seqs == [("ping", 1), ("execute", 2), ("file_read", 3)]
        assert all(_genuine(frame, agent) for frame in ws.wire())
        assert all(frame["session_token"] == agent.session_token for frame in ws.wire())

    async def test_a_stream_request_is_signed_and_sequenced_too(self):
        reg, agent, ws = await _registered(capabilities=("ping", "execute_stream"))
        items = [item async for item in reg.stream_command_from_agent("SIGN001", "npm test", timeout=0.05)]

        (frame,) = ws.wire()
        assert frame["type"] == "execute_stream" and frame["seq"] == 1
        assert _genuine(frame, agent)
        assert items[-1]["type"] == "end"

    async def test_the_sequence_starts_after_registered_and_never_repeats(self):
        """Sequence numbers are per connection: one long-lived agent, many
        frames, every number used once and in order."""
        reg, agent, ws = await _registered()
        for _ in range(5):
            await reg.ping_agent("SIGN001")

        assert [f["seq"] for f in ws.wire()] == [1, 2, 3, 4, 5]
        assert agent.outbound_seq == 5

    async def test_a_re_registration_starts_its_own_sequence_and_secret(self):
        """The laptop reconnects: a new session, numbered from 1 again under a
        new secret — a frame captured on the old connection verifies nowhere."""
        reg, first, old_ws = await _registered("SIGN002")
        await reg.ping_agent("SIGN002")
        new_ws = FakeSocket()
        second = await reg.register_agent(
            device_id="SIGN002", hostname="H", platform="Windows", websocket=new_ws,
            protocol_version=4, agent_version="test", capabilities=("ping",),
        )

        await reg.ping_agent("SIGN002")

        (frame,) = new_ws.wire()
        assert frame["seq"] == 1
        assert second.hmac_secret != first.hmac_secret
        assert isinstance(
            hmac_auth.verify_frame(frame, first.hmac_secret), hmac_auth.FrameRejected
        )
        assert len(old_ws.wire()) == 1


class TestTheSendPathIsGated:
    async def test_the_send_function_refuses_an_undeclared_type_itself(self):
        """The capability check is not only the callers' job: the one function
        that writes to the socket refuses an undeclared type by itself."""
        reg, agent, ws = await _registered(capabilities=("ping",))

        outcome = await reg.send_frame(agent, {"type": "teleport", "request_id": "r"})

        assert outcome["success"] is False
        assert outcome["error_type"] == "unsupported_capability"
        assert ws.frames == []

    async def test_a_dead_socket_is_a_typed_failure_not_an_exception(self):
        reg, agent, ws = await _registered(fail=True)

        outcome = await reg.send_frame(agent, {"type": "ping"})

        assert outcome == {
            **outcome, "success": False, "error_type": "send_failed",
        }

    async def test_a_failed_send_leaves_no_waiter_behind(self):
        """`send_agent_request` parks a waiter before writing to the socket.
        When the write fails the waiter used to stay parked for good."""
        reg, agent, _ = await _registered(fail=True)

        result = await reg.send_agent_request("SIGN001", {"type": "file_read", "path": "x"}, wait_timeout=60)

        assert result["error_type"] == "send_failed"
        assert agent.pending_responses == {}

    async def test_a_failed_stream_send_ends_the_stream_with_the_typed_failure(self):
        reg, _, _ = await _registered(capabilities=("ping", "execute_stream"), fail=True)

        items = [item async for item in reg.stream_command_from_agent("SIGN001", "npm test")]

        assert [item["type"] for item in items] == ["end"]
        assert items[0]["error_type"] == "send_failed"

    async def test_a_frame_that_failed_to_write_still_consumes_its_number(self):
        """A number that may have reached the agent is never reused: the
        receiver would refuse the next frame as a replay."""
        reg, agent, _ = await _registered(fail=True)
        await reg.send_frame(agent, {"type": "ping"})
        agent.websocket = FakeSocket()

        await reg.send_frame(agent, {"type": "ping"})

        assert json.loads(agent.websocket.frames[0])["seq"] == 2


# ─────────────────────────────────────────────────────────────────────────────
# One writer per socket
# ─────────────────────────────────────────────────────────────────────────────

#: Every method a WebSocket (or a raw socket) writes with.
SEND_METHODS = frozenset({"send", "send_text", "send_bytes", "send_binary", "send_json", "send_str"})

#: The only socket writes in the Backend, by module (from src/jarvis) and
#: method. `AgentRegistry.send_frame` sends every frame to a laptop; the two
#: handshake frames in agent_ws.py are necessarily unsigned — they are what
#: carries the secret, and they are protected by the Admin key, the device
#: token and TLS instead; pairing.py writes to the PHONE's socket.
ALLOWED_SOCKET_WRITES = {
    "devices/agent_registry.py": {"send_text": 1},
    "api/v1/agent_ws.py": {"send_text": 2},
    "api/v1/pairing.py": {"send_json": 6},
}


def socket_writes(tree: ast.AST) -> dict[str, int]:
    """Every call to a socket's send method in `tree`, counted by method —
    whatever the receiver is called, and whatever the argument looks like.
    (`send_text(json.dumps(…))` was all an earlier guard looked for; `.send(…)`
    and `.send_bytes(…)` went past it.)"""
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in SEND_METHODS:
            counts[node.func.attr] = counts.get(node.func.attr, 0) + 1
    return counts


def stray_socket_writes(modules: dict[str, ast.AST]) -> dict[str, dict[str, int]]:
    """`modules` (path from src/jarvis → tree) reduced to the writes the
    allow-list above does not name: by module, method and count."""
    strays = {}
    for path, tree in modules.items():
        counts = socket_writes(tree)
        allowed = ALLOWED_SOCKET_WRITES.get(path, {})
        extra = {method: count for method, count in counts.items() if count != allowed.get(method)}
        if extra:
            strays[path] = extra
    return strays


class TestOnlyTheRegistryWritesToAnAgentSocket:
    def test_no_other_module_can_put_a_frame_on_an_agent_socket(self):
        """`AgentRegistry.send_frame` is the only writer to a laptop."""
        src = REPO_ROOT / "src" / "jarvis"
        modules = {
            path.relative_to(src).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
            for path in tracked_files("src/jarvis", suffixes={".py"})
        }

        assert stray_socket_writes(modules) == {}

    def test_the_guard_sees_every_send_method(self):
        """Q. A fixture module with a forbidden call in every shape a socket
        can be written in — all caught; what is no socket write is not."""
        fixture = (
            "async def smuggle(ws, frame, raw, queue):\n"
            "    await ws.send(json.dumps(frame))\n"
            "    await ws.send_bytes(raw)\n"
            "    await ws.send_json(frame)\n"
            "    await ws.send_text('not even json')\n"
            "    await ws.send_binary(raw)\n"
            "    await ws.send_str('x')\n"
            "    laptop.websocket.send_text(frame)\n"     # no await, no json: still a write
            "    queue.put_nowait(frame)\n"
            "    await send_frame(ws, frame)\n"
        )

        everything = {
            "send": 1, "send_bytes": 1, "send_json": 1, "send_text": 2, "send_binary": 1, "send_str": 1,
        }
        assert socket_writes(ast.parse(fixture)) == everything
        # Where it matters: the same module planted anywhere in the Backend is
        # caught, method by method ...
        assert stray_socket_writes({"api/v1/mobile/git.py": ast.parse(fixture)}) == {"api/v1/mobile/git.py": everything}
        # ... and under an allowed name, only what the allowance names passes.
        assert stray_socket_writes({"api/v1/agent_ws.py": ast.parse(fixture)}) == {
            "api/v1/agent_ws.py": {method: count for method, count in everything.items() if method != "send_text"},
        }
        assert stray_socket_writes({"api/v1/agent_ws.py": ast.parse("await ws.send_text('a')\nawait ws.send_text('b')")}) == {}
        assert stray_socket_writes({"api/v1/agent_ws.py": ast.parse("await ws.send_text('a')")}) == {
            "api/v1/agent_ws.py": {"send_text": 1},
        }


# ─────────────────────────────────────────────────────────────────────────────
# The Backend's inbound gate
# ─────────────────────────────────────────────────────────────────────────────


async def _until_sent(ws: FakeSocket, count: int = 1) -> None:
    for _ in range(50):
        await asyncio.sleep(0)
        if len(ws.frames) >= count:
            return
    raise AssertionError("nothing was put on the wire")


def _notices(ws: FakeSocket, peer_or_agent) -> list[dict]:
    """The typed-error frames the Backend sent on `ws`, each verified."""
    secret = getattr(peer_or_agent, "secret", None) or peer_or_agent.hmac_secret
    out = []
    for frame in ws.wire():
        if frame.get("type") == "error":
            assert isinstance(hmac_auth.verify_frame(frame, secret, last_seq=0), hmac_auth.FrameAccepted)
            out.append(frame)
    return out


def _seconds_in(error: str) -> float:
    """The offset a clock-skew message states, e.g. '... clock is 312 s ahead
    of ...'. Whole seconds on the wire, so a test compares with a tolerance."""
    match = re.search(r"clock is (\d+) s (ahead of|behind)", error)
    assert match, error
    return int(match.group(1))


class TestInboundGate:
    async def test_an_unsigned_frame_is_dropped_and_counted(self):
        reg, agent, _ = await _registered()

        verdict = await reg.verify_inbound(agent, json.dumps({"type": "pong"}))

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.UNSIGNED
        assert agent.rejected_frames == {"unsigned": 1}

    async def test_a_tampered_frame_is_dropped_and_counted(self):
        reg, agent, _ = await _registered()
        frame = signed(agent.hmac_secret, 1, "pong")
        frame["type"] = "result"  # genuine signature, different frame

        verdict = await reg.verify_inbound(agent, json.dumps(frame))

        assert verdict.reason == hmac_auth.BAD_SIGNATURE
        assert agent.rejected_frames == {"bad_signature": 1}

    async def test_the_signature_only_bypass_is_closed_at_the_gate(self):
        """A frame with a signature but no timestamp used to be let through:
        the gate dropped every failed verification but `missing_hmac_fields`."""
        reg, agent, _ = await _registered()
        frame = {"type": "result", "request_id": "r", "success": True,
                 "stdout": "spoofed", "_hmac_signature": "not-a-signature"}

        verdict = await reg.verify_inbound(agent, json.dumps(frame))

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert agent.rejected_frames == {"unsigned": 1}

    async def test_a_replayed_frame_is_refused_and_does_not_move_the_sequence(self):
        reg, agent, _ = await _registered()
        pong = signed(agent.hmac_secret, 1, "pong")

        first = await reg.verify_inbound(agent, json.dumps(pong))
        replay = await reg.verify_inbound(agent, json.dumps(pong))
        nxt = await reg.verify_inbound(agent, json.dumps(signed(agent.hmac_secret, 2, "pong")))

        assert isinstance(first, hmac_auth.FrameAccepted) and first.seq == 1
        assert isinstance(replay, hmac_auth.FrameRejected)
        assert replay.reason == hmac_auth.BAD_SEQUENCE
        assert isinstance(nxt, hmac_auth.FrameAccepted) and nxt.seq == 2
        assert agent.rejected_frames == {"bad_sequence": 1}

    async def test_a_forged_high_sequence_cannot_push_the_counter_past_real_frames(self):
        reg, agent, _ = await _registered()
        forged = signed("not-this-sessions-secret", 5000, "pong")

        rejected = await reg.verify_inbound(agent, json.dumps(forged))
        real = await reg.verify_inbound(agent, json.dumps(signed(agent.hmac_secret, 1, "pong")))

        assert rejected.reason == hmac_auth.BAD_SIGNATURE
        assert isinstance(real, hmac_auth.FrameAccepted) and real.seq == 1

    async def test_a_correct_stream_passes(self):
        reg, agent, _ = await _registered()

        verdicts = [
            await reg.verify_inbound(agent, json.dumps(signed(agent.hmac_secret, seq, "pong")))
            for seq in (1, 2, 3, 4)
        ]

        assert [v.seq for v in verdicts] == [1, 2, 3, 4]
        assert agent.inbound_seq == 4
        assert agent.rejected_frames == {}

    @pytest.mark.parametrize("raw", ["not json", "[1, 2, 3]", '"text"', "null"])
    async def test_an_unreadable_frame_is_dropped_not_fatal(self, raw):
        reg, agent, _ = await _registered()

        verdict = await reg.verify_inbound(agent, raw)

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.UNREADABLE
        assert agent.rejected_frames == {"unreadable": 1}

    async def test_a_signed_frame_with_no_sequence_is_dropped_and_counted(self, jarvis_logs):
        """Dropped like a replay, counted under `bad_sequence`, and logged by
        its type and the reason — never its payload. The counter does not
        move, so the next real frame is judged exactly as it would have been."""
        reg, agent, _ = await _registered()
        jarvis_logs.clear()
        frame = signed(agent.hmac_secret, None, "execute", command="echo the-payload", request_id="r")

        verdict = await reg.verify_inbound(agent, json.dumps(frame))

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert verdict.reason == hmac_auth.BAD_SEQUENCE
        assert agent.rejected_frames == {"bad_sequence": 1}
        assert agent.inbound_seq == 0
        out = jarvis_logs.text
        assert "bad_sequence" in out and "execute" in out and "no seq" in out
        assert "the-payload" not in out

    async def test_a_seq_less_frame_does_not_push_the_counter(self, jarvis_logs):
        """What follows a refused seq-less frame is judged on its own number."""
        reg, agent, _ = await _registered()
        await reg.verify_inbound(agent, json.dumps(signed(agent.hmac_secret, None, "pong")))

        real = await reg.verify_inbound(agent, json.dumps(signed(agent.hmac_secret, 1, "pong")))

        assert isinstance(real, hmac_auth.FrameAccepted) and real.seq == 1
        assert agent.rejected_frames == {"bad_sequence": 1}


class TestLenientModeIsOptIn:
    def test_hmac_strict_is_on_by_default(self, monkeypatch):
        from jarvis.config import get_settings
        monkeypatch.delenv("JARVIS_HMAC_STRICT", raising=False)
        get_settings.cache_clear()
        try:
            assert get_settings().hmac_strict is True
        finally:
            get_settings.cache_clear()

    async def test_unsigned_frames_are_taken_as_given_only_when_hmac_strict_is_off(self, monkeypatch):
        from jarvis.config import get_settings
        monkeypatch.setenv("JARVIS_HMAC_STRICT", "false")
        get_settings.cache_clear()
        try:
            reg, agent, _ = await _registered()

            verdict = await reg.verify_inbound(agent, json.dumps({"type": "pong", "seq": 1}))
        finally:
            get_settings.cache_clear()

        assert isinstance(verdict, hmac_auth.FrameAccepted)
        assert agent.rejected_frames == {}

    async def test_lenient_mode_still_drops_a_tampered_frame(self, monkeypatch):
        from jarvis.config import get_settings
        monkeypatch.setenv("JARVIS_HMAC_STRICT", "false")
        get_settings.cache_clear()
        try:
            reg, agent, _ = await _registered()
            frame = signed(agent.hmac_secret, 1, "pong")
            frame["type"] = "result"

            verdict = await reg.verify_inbound(agent, json.dumps(frame))
        finally:
            get_settings.cache_clear()

        assert isinstance(verdict, hmac_auth.FrameRejected)
        assert agent.rejected_frames == {"bad_signature": 1}


class TestClockSkewIsATypedError:
    async def test_a_skewed_answer_fails_its_request_at_once_with_clock_skew(self):
        """The laptop answered; its clock is 10 minutes off. The phone used to
        wait out the whole timeout — now it gets the reason."""
        reg, agent, ws = await _registered()
        pending = asyncio.ensure_future(
            reg.send_agent_request("SIGN001", {"type": "file_read", "path": "x"}, wait_timeout=60)
        )
        await _until_sent(ws)
        skewed = signed(agent.hmac_secret, 1, "file_content", request_id=ws.wire()[0]["request_id"],
                         success=True, content="ok", timestamp=int(time.time()) - 600)

        verdict = await reg.verify_inbound(agent, json.dumps(skewed))
        result = await asyncio.wait_for(pending, timeout=5)

        assert verdict.reason == hmac_auth.CLOCK_SKEW
        assert result["success"] is False
        assert result["error_type"] == "clock_skew"
        assert _seconds_in(result["error"]) == pytest.approx(600, abs=2)
        assert "behind the server's" in result["error"]
        assert result["request_id"] == ws.wire()[0]["request_id"]

    async def test_the_agent_is_told_about_the_skew_once_per_interval(self):
        reg, agent, ws = await _registered()
        for seq in (1, 2, 3):
            skewed = signed(agent.hmac_secret, seq, "pong", timestamp=int(time.time()) + 312)
            await reg.verify_inbound(agent, json.dumps(skewed))

        notices = _notices(ws, agent)
        assert len(notices) == 1, "one notice per interval, never one per frame"
        (notice,) = notices
        assert notice["error_type"] == "clock_skew"
        assert _seconds_in(notice["error"]) == pytest.approx(312, abs=2)
        assert "ahead of the server's" in notice["error"]
        assert notice["clock_offset_seconds"] == pytest.approx(312, abs=2)
        assert abs(notice["server_time"] - time.time()) < 5
        assert agent.rejected_frames == {"clock_skew": 3}

    async def test_a_forged_stale_frame_draws_no_notice(self):
        """Only a frame the agent really signed gets a reply. A forged one is
        dropped in silence, so nothing unauthenticated can make the Backend
        answer."""
        reg, agent, ws = await _registered()
        forged = {"type": "pong", "seq": 1, "_hmac_timestamp": str(int(time.time()) - 900),
                  "_hmac_signature": "0" * 64}

        verdict = await reg.verify_inbound(agent, json.dumps(forged))

        assert verdict.reason == hmac_auth.BAD_SIGNATURE
        assert _notices(ws, agent) == []

    async def test_a_skewed_stream_chunk_ends_the_stream_with_clock_skew(self):
        reg, agent, ws = await _registered(capabilities=("ping", "execute_stream"))
        pending = asyncio.ensure_future(
            anext(reg.stream_command_from_agent("SIGN001", "npm test", timeout=60))
        )
        await _until_sent(ws)
        skewed = signed(agent.hmac_secret, 1, "stream_chunk", data="partial",
                         request_id=ws.wire()[0]["request_id"], timestamp=int(time.time()) - 600)

        await reg.verify_inbound(agent, json.dumps(skewed))
        item = await asyncio.wait_for(pending, timeout=5)

        assert item["type"] == "end"
        assert item["error_type"] == "clock_skew"
        assert item["success"] is False


# ─────────────────────────────────────────────────────────────────────────────
# The gate as the real WebSocket handler uses it
# ─────────────────────────────────────────────────────────────────────────────


def _register(capabilities=("ping", "execute")) -> dict:
    return {"type": "register", "hostname": "TEST-LAPTOP", "platform": "Windows",
            "protocol_version": 4, "agent_version": "test", "capabilities": list(capabilities)}


@contextmanager
def _agent_socket(client, device_id="GATE001", **capabilities):
    """A fake agent registered on the real app. Yields its socket, its signing
    state and the `registered` frame the server answered."""
    with client.websocket_connect(f"/api/v1/ws/agents/{device_id}") as ws:
        ws.send_text(json.dumps(_register(capabilities=capabilities or ("ping", "execute"))))
        registered = json.loads(ws.receive_text())
        assert registered["type"] == "registered", registered
        yield ws, SigningPeer(registered), registered


def _phone_execute(client, device_id: str, pool: ThreadPoolExecutor) -> Future:
    """The phone's execute request, in flight — it can only finish once the
    agent answers."""
    return pool.submit(
        client.post, f"/api/v1/ws/agents/{device_id}/execute",
        json={"command": "echo hi", "timeout": 5},
    )


class TestTheGateOnTheSocket:
    def test_an_unsigned_answer_is_dropped_and_the_signed_one_answers(self, live_client):
        with _agent_socket(live_client, "GATE001") as (ws, peer, _):
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = _phone_execute(live_client, "GATE001", pool)
                frame = json.loads(next_frame(pool, ws))
                ws.send_text(json.dumps({
                    "type": "result", "request_id": frame["request_id"],
                    "success": True, "stdout": "spoofed", "stderr": "", "exit_code": 0,
                }))
                peer.send(ws, "result", request_id=frame["request_id"],
                          success=True, stdout="real", stderr="", exit_code=0)
                resp = pending.result(timeout=15)
                # While the socket is still open: a closed one is unregistered.
                listed = live_client.get("/api/v1/ws/agents/GATE001").json()["agent"]

        assert resp.json()["stdout"] == "real"
        assert listed["rejected_frames"] == {"unsigned": 1}

    def test_a_skewed_answer_is_a_typed_error_to_the_phone_and_a_notice_to_the_agent(
        self, live_client
    ):
        with _agent_socket(live_client, "GATE002") as (ws, peer, _):
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = _phone_execute(live_client, "GATE002", pool)
                frame = json.loads(next_frame(pool, ws))
                peer.send(ws, "result", request_id=frame["request_id"], success=True,
                          stdout="late", stderr="", exit_code=0,
                          timestamp=int(time.time()) - 600)
                resp = pending.result(timeout=15)
                notice = json.loads(next_frame(pool, ws))

        body = resp.json()
        assert body["error_type"] == "clock_skew"
        assert body["stdout"] == ""
        assert notice["type"] == "error" and notice["error_type"] == "clock_skew"
        assert isinstance(hmac_auth.verify_frame(notice, peer.secret, last_seq=1), hmac_auth.FrameAccepted)

    def test_the_frame_the_agent_receives_is_signed_with_the_issued_secret(self, live_client):
        with _agent_socket(live_client, "GATE003") as (ws, peer, _):
            with ThreadPoolExecutor(max_workers=2) as pool:
                _phone_execute(live_client, "GATE003", pool)
                frame = json.loads(next_frame(pool, ws))
                peer.send(ws, "result", request_id=frame["request_id"],
                          success=True, stdout="", stderr="", exit_code=0)

        assert frame["type"] == "execute" and frame["seq"] == 1
        assert isinstance(hmac_auth.verify_frame(frame, peer.secret, last_seq=0), hmac_auth.FrameAccepted)


# ─────────────────────────────────────────────────────────────────────────────
# Laptop Agent — the script imported as a standalone module
# ─────────────────────────────────────────────────────────────────────────────

AGENT_SECRET = "the-secret-" + "the-server-issues-in-registered"
ADMIN_KEY = "sk-live-" + "admin-key-9f9f9f"


def _registered_frame(**extra) -> dict:
    return {
        "type": "registered", "device_id": "ABCDEF", "message": "ok",
        "protocol_version": 4, "session_token": "sess-token", "hmac_secret": AGENT_SECRET,
        "capabilities": ["ping", "execute", "execute_stream"], **extra,
    }


class FakeServerSocket:
    """The server's end of the agent's socket: scripted replies, and a record
    of every frame the agent sends."""

    def __init__(self, replies=()):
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

    async def close(self):
        pass


class FakeServer:
    """The Backend's end of a test agent's socket: signs with the secret it
    issued (see `tests.wire.SigningPeer`) — the shared signing helper, so a
    fake server here and the real one are held to the same frames."""

    def __init__(self):
        self.peer = SigningPeer({"hmac_secret": AGENT_SECRET})

    def frame(self, type: str, **payload) -> dict:
        return self.peer.frame(type, **payload)

    def text(self, type: str, **payload) -> str:
        return json.dumps(self.frame(type, **payload))


def _agent(tmp_path, monkeypatch, server_url="https://neo-api-oths.onrender.com", api_key=None, setup=None):
    """A real agent built against `server_url`; `websockets.connect` is
    replaced. `setup(mod)` runs before the agent is constructed. Returns
    (module, agent, connect calls)."""
    mod = load_agent_module(tmp_path, monkeypatch)
    if setup is not None:
        setup(mod)
    if api_key is None:
        monkeypatch.delenv("JARVIS_API_KEY", raising=False)
    else:
        monkeypatch.setenv("JARVIS_API_KEY", api_key)
    monkeypatch.setattr(mod, "SERVER_URL", server_url)
    calls: list = []

    async def fake_connect(url, **kwargs):
        calls.append((url, kwargs))
        return FakeServerSocket([json.dumps(_registered_frame())])

    monkeypatch.setattr(mod.websockets, "connect", fake_connect)
    return mod, mod.JarvisAgent(), calls


def _header_argument(kwargs: dict) -> dict:
    """The headers `websockets.connect` was given, whichever name this
    install uses for them."""
    name = "additional_headers" if "additional_headers" in kwargs else "extra_headers"
    return dict(kwargs[name])


CLEAR_TEXT_REMOTE = [
    "http://neo-api-oths.onrender.com",
    "ws://neo-api-oths.onrender.com",
    "http://192.168.1.20:8000",
    "http://[2001:db8::1]:8000",
    "http://localhost.evil.com",      # 'localhost' in the name, not in the address
    "http://evil-localhost.com",
    "http://127.0.0.1.evil.com",
]


class TestTransportPolicy:
    @pytest.mark.parametrize("server_url", CLEAR_TEXT_REMOTE)
    def test_a_clear_text_remote_server_is_refused(self, tmp_path, monkeypatch, capsys, server_url):
        """Over `ws://` the Admin key and every command travel in clear text.
        The agent used to accept `http://` for any host."""
        mod, agent, calls = _agent(tmp_path, monkeypatch, server_url=server_url)

        assert asyncio.run(agent.connect()) is False

        assert calls == [], "a refused transport must never be dialled"
        out = capsys.readouterr().out
        assert "Refusing to connect" in out
        assert "https://" in out  # and how to fix it

    @pytest.mark.parametrize(
        "server_url",
        [
            "https://neo-api-oths.onrender.com",
            "wss://neo-api-oths.onrender.com",
            "neo-api-oths.onrender.com",            # no scheme: assume TLS
        ],
    )
    def test_a_tls_server_is_dialled_over_wss(self, tmp_path, monkeypatch, server_url):
        mod, agent, calls = _agent(tmp_path, monkeypatch, server_url=server_url)

        assert asyncio.run(agent.connect()) is True

        [(url, _)] = calls
        assert url == f"wss://neo-api-oths.onrender.com/api/v1/ws/agents/{mod.PAIRING_CODE}"

    @pytest.mark.parametrize(
        ("server_url", "host"),
        [
            ("http://localhost:8000", "localhost:8000"),
            ("http://127.0.0.1:8000", "127.0.0.1:8000"),
            ("http://[::1]:8000", "[::1]:8000"),
            ("ws://localhost:8000", "localhost:8000"),
            ("http://LOCALHOST:8000", "LOCALHOST:8000"),
        ],
    )
    def test_loopback_stays_available_for_local_dev(self, tmp_path, monkeypatch, server_url, host):
        mod, agent, calls = _agent(tmp_path, monkeypatch, server_url=server_url)

        assert asyncio.run(agent.connect()) is True

        [(url, _)] = calls
        assert url == f"ws://{host}/api/v1/ws/agents/{mod.PAIRING_CODE}"

    def test_a_trailing_slash_on_the_server_url_does_not_double_the_path_separator(self, tmp_path, monkeypatch):
        mod, agent, calls = _agent(tmp_path, monkeypatch, server_url="https://example.com/")

        asyncio.run(agent.connect())

        assert calls[0][0] == f"wss://example.com/api/v1/ws/agents/{mod.PAIRING_CODE}"

    async def test_a_refused_transport_is_not_retried(self, tmp_path, monkeypatch, capsys):
        """Retrying cannot change the answer. The loop must stop asking — and
        idle rather than exit, since the launcher restarts an exited agent."""
        mod, agent, calls = _agent(tmp_path, monkeypatch, server_url="http://neo-api-oths.onrender.com")
        real_sleep = asyncio.sleep

        async def instant_sleep(delay):
            await real_sleep(0)

        monkeypatch.setattr(mod, "_pause", instant_sleep)

        run = asyncio.ensure_future(agent.run())
        try:
            for _ in range(20):
                await real_sleep(0.01)
        finally:
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run

        assert calls == []
        assert "NOT retrying" in capsys.readouterr().out


class TestAdminKeyTravelsInAHeader:
    def test_the_key_is_sent_as_a_header_and_never_in_the_url(self, tmp_path, monkeypatch):
        """It used to be the `?api_key=` query parameter — in every proxy and
        server access log along the way."""
        mod, agent, calls = _agent(tmp_path, monkeypatch, api_key=ADMIN_KEY)

        assert asyncio.run(agent.connect()) is True

        [(url, kwargs)] = calls
        assert "api_key" not in url and ADMIN_KEY not in url
        assert _header_argument(kwargs) == {"X-API-Key": ADMIN_KEY}

    def test_the_header_argument_follows_the_installed_websockets(self, tmp_path, monkeypatch):
        """`additional_headers` since websockets 14, `extra_headers` before;
        the installer does not pin the version."""
        mod = load_agent_module(tmp_path, monkeypatch)
        monkeypatch.setenv("JARVIS_API_KEY", ADMIN_KEY)
        seen: list = []

        def old_connect(uri, extra_headers=None, **kwargs):
            # The real connect() returns something the caller awaits.
            seen.append((uri, extra_headers))

            async def opened():
                return FakeServerSocket([json.dumps(_registered_frame())])

            return opened()

        monkeypatch.setattr(mod.websockets, "connect", old_connect)

        assert asyncio.run(mod.JarvisAgent().connect()) is True

        [(uri, headers)] = seen
        assert headers == {"X-API-Key": ADMIN_KEY}
        assert "api_key" not in uri

    def test_without_a_key_no_header_is_sent(self, tmp_path, monkeypatch):
        mod, agent, calls = _agent(tmp_path, monkeypatch, api_key=None)

        assert asyncio.run(agent.connect()) is True

        (_, kwargs) = calls[0]
        assert "additional_headers" not in kwargs and "extra_headers" not in kwargs

    def test_no_log_line_contains_the_key(self, tmp_path, monkeypatch, capsys):
        """On success and on failure — even when the library's exception
        repeats the header it rejected."""
        mod, agent, _ = _agent(tmp_path, monkeypatch, api_key=ADMIN_KEY)

        async def connect_rejecting_header(url, **kwargs):
            raise ValueError(f"invalid header value {ADMIN_KEY!r}")

        monkeypatch.setattr(mod.websockets, "connect", connect_rejecting_header)

        assert asyncio.run(agent.connect()) is False

        out = capsys.readouterr().out
        assert out, "the failure was not logged at all"
        assert ADMIN_KEY not in out
        assert "<api-key>" in out


# ─────────────────────────────────────────────────────────────────────────────
# Laptop Agent: its side of the gate, and the request ledger
# ─────────────────────────────────────────────────────────────────────────────


async def _connected(tmp_path, monkeypatch, registered=None, setup=None) -> tuple:
    """A real agent through its real `connect()`, registered against a fake
    server. Returns (module, agent, server). The agent's frames are in
    `agent.ws.sent`; the test feeds it with `server.text(...)`. `setup(mod)`
    runs before the agent exists — for the module's tuning constants.

    The manual terminal is granted, the way a laptop user grants it: the
    shell lines these tests type are the manual terminal's shape (#25), and
    nothing runs on it until `--grant manual_terminal`."""
    mod, agent, _ = _agent(tmp_path, monkeypatch, setup=setup)
    if registered is not None:
        monkeypatch.setattr(mod.websockets, "connect", lambda url, **kw: _opening([json.dumps(registered)]))
    assert await agent.connect() is True
    assert mod.main(["--grant", "manual_terminal"]) == 0
    agent.ws.sent.clear()  # the handshake is over; what follows is the session
    return mod, agent, FakeServer()


def _opening(replies):
    async def opened():
        return FakeServerSocket(replies)
    return opened()


def _verified_by_backend(frame: dict, last_seq: int) -> bool:
    """The Backend's own verifier judges a frame the real agent built."""
    return isinstance(hmac_auth.verify_frame(frame, AGENT_SECRET, last_seq=last_seq), hmac_auth.FrameAccepted)


def _payload(frame: dict) -> dict:
    """A frame without its authentication fields: what it says."""
    return {k: v for k, v in frame.items() if not k.startswith("_hmac_") and k != "seq"}


def _append_line(path, mod) -> str:
    """A shell command that leaves a trace in `path` each time it runs."""
    return f'echo ran>> "{path}"' if mod.platform.system() == "Windows" else f'echo ran >> "{path}"'


def _lines(path) -> int:
    return path.read_text().count("ran") if path.exists() else 0


class TestTheAgentSignsWhatItSends:
    async def test_every_frame_leaves_signed_and_in_sequence(self, tmp_path, monkeypatch):
        """The Backend's verifier — not the agent's own code — accepts each
        frame, and the numbers run 1, 2, 3."""
        mod, agent, server = await _connected(tmp_path, monkeypatch)

        await agent.handle_message(server.text("ping", request_id="p1"))
        await agent.handle_message(server.text("ping", request_id="p2"))
        await agent.handle_message(server.text("execute", origin="human", command="echo hi", request_id="r1"))

        pong, pong2, result = agent.ws.sent
        assert (pong["type"], pong2["type"], result["type"]) == ("pong", "pong", "result")
        assert [f["seq"] for f in agent.ws.sent] == [1, 2, 3]
        assert all(_verified_by_backend(f, last_seq=i) for i, f in enumerate(agent.ws.sent))

    async def test_the_agents_verifier_accepts_what_the_backend_signs(self, tmp_path, monkeypatch):
        """The other direction of the same agreement: a frame the Backend's
        `sign_message` built is acted on."""
        mod, agent, server = await _connected(tmp_path, monkeypatch)

        await agent.handle_message(json.dumps(signed(AGENT_SECRET, 1, "ping", request_id="p")))

        assert [f["type"] for f in agent.ws.sent] == ["pong"]


class TestTheAgentsGate:
    async def test_an_unsigned_command_is_refused_and_never_runs(self, tmp_path, monkeypatch, capsys):
        """A Backend that does not sign (anything older than #24) must not be
        obeyed: before, the agent ran whatever reached the socket."""
        mod, agent, _ = await _connected(tmp_path, monkeypatch)
        marker = tmp_path / "ran.txt"

        await agent.handle_message(json.dumps({
            "type": "execute", "command": _append_line(marker, mod), "request_id": "r",
            "session_token": "sess-token",  # what used to be the only credential
        }))

        assert _lines(marker) == 0
        # Not obeyed — but answered, so a Backend that predates signing sees
        # its request fail at once with the reason instead of timing out.
        (reply,) = agent.ws.sent
        assert (reply["type"], reply["error_type"]) == ("error", "unauthorized")
        assert reply["request_id"] == "r"
        assert "unsigned" in capsys.readouterr().out

    @pytest.mark.parametrize("field", ["command", "request_id"])
    async def test_a_tampered_command_is_refused_and_never_runs(self, tmp_path, monkeypatch, capsys, field):
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        marker = tmp_path / "ran.txt"
        frame = server.frame("execute", origin="human", command=_append_line(marker, mod), request_id="r")
        frame[field] = "echo tampered" if field == "command" else "r-tampered"

        await agent.handle_message(json.dumps(frame))

        assert _lines(marker) == 0
        (reply,) = agent.ws.sent
        assert (reply["type"], reply["error_type"]) == ("error", "unauthorized")
        assert reply["request_id"] == ("r" if field == "command" else "r-tampered")
        assert "bad_signature" in capsys.readouterr().out

    async def test_a_replayed_frame_is_refused_by_its_sequence(self, tmp_path, monkeypatch, capsys):
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        ping = server.text("ping", request_id="p")

        await agent.handle_message(ping)
        await agent.handle_message(ping)  # captured, sent again verbatim

        assert [f["type"] for f in agent.ws.sent] == ["pong"]  # answered once
        assert "replayed" in capsys.readouterr().out

    async def test_a_forged_high_sequence_cannot_push_the_counter_past_real_frames(self, tmp_path, monkeypatch):
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        forged = json.dumps(signed("not-the-sessions-secret", 5000, "ping", request_id="p"))

        await agent.handle_message(forged)
        await agent.handle_message(server.text("ping", request_id="p"))

        # The forged frame is answered unauthorized; the real one, seq 1, still
        # passes — the counter never moved to 5000.
        assert [f["type"] for f in agent.ws.sent] == ["error", "pong"]

    async def test_a_signed_frame_with_no_sequence_is_refused_and_never_runs(
        self, tmp_path, monkeypatch, capsys
    ):
        """Protocol 4 has no seq-less transition on the laptop either (#57):
        the Backend always numbers its frames. This one is genuine — signed
        with this session's secret — and still refused, unconditionally: the
        gate consults the frame, the secret and the counter, nothing else.
        Nothing runs; the reason is logged by type and never by payload; it is
        counted; and nothing is sent back, exactly as for a replay."""
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        marker = tmp_path / "ran.txt"
        seq_less = json.dumps(signed(
            AGENT_SECRET, None, "execute", origin="human",
            command=_append_line(marker, mod), request_id="r",
        ))

        await agent.handle_message(seq_less)

        assert _lines(marker) == 0
        assert agent.ws.sent == []
        assert agent._rejected == {"bad_sequence": 1}
        out = capsys.readouterr().out
        assert "no sequence" in out and "(execute)" in out
        assert str(marker) not in out

    async def test_the_next_numbered_frame_still_passes_after_a_seq_less_one(self, tmp_path, monkeypatch):
        """A refused seq-less frame leaves the counter where it was, so the
        Backend's real next frame — seq 1 — is accepted as usual."""
        mod, agent, server = await _connected(tmp_path, monkeypatch)

        await agent.handle_message(json.dumps(signed(AGENT_SECRET, None, "ping", request_id="p")))
        await agent.handle_message(server.text("ping", request_id="p"))

        assert [f["type"] for f in agent.ws.sent] == ["pong"]
        assert agent._inbound_seq == 1

    @pytest.mark.parametrize(
        "seq", [None, "1", 1.0, True, 0, -1, 1],
        ids=["absent", "str", "float", "bool", "zero", "negative", "replayed"],
    )
    def test_the_agents_verifier_refuses_every_sequence_but_the_next_one(self, tmp_path, monkeypatch, seq):
        """The gate as a pure function, over everything a peer can put in
        `seq`: nothing but an integer that advances past the last one is
        accepted. (`1` is judged against a last seq of 1 — a replay of itself.)"""
        mod = load_agent_module(tmp_path, monkeypatch)
        last = 1 if seq == 1 else 0

        assert mod._verify_inbound(signed(AGENT_SECRET, seq, "ping"), AGENT_SECRET, last) == (
            None, ("bad_sequence", None),
        )
        assert mod._verify_inbound(signed(AGENT_SECRET, last + 1, "ping"), AGENT_SECRET, last) == (
            last + 1, None,
        )

    async def test_a_clock_skewed_command_is_refused_with_a_typed_reply(self, tmp_path, monkeypatch, capsys):
        """The server's clock and this laptop's differ by ten minutes: the
        frame cannot be verified, so it does not run. The server gets the
        reason it can act on, and the operator gets the number."""
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        marker = tmp_path / "ran.txt"
        skewed = json.dumps(server.peer.frame(
            "execute", origin="human", request_id="r", command=_append_line(marker, mod),
            timestamp=int(time.time()) - 600,
        ))

        await agent.handle_message(skewed)

        assert _lines(marker) == 0
        (reply,) = agent.ws.sent
        assert reply["type"] == "error" and reply["error_type"] == "clock_skew"
        assert reply["request_id"] == "r"
        assert reply["clock_offset_seconds"] == pytest.approx(-600, abs=2)
        assert _verified_by_backend(reply, last_seq=0)
        out = capsys.readouterr().out
        assert "CLOCK SKEW" in out
        assert _seconds_in(out) == pytest.approx(600, abs=2)

    async def test_the_skew_is_logged_once_per_however_many_frames(self, tmp_path, monkeypatch, capsys):
        mod, agent, server = await _connected(tmp_path, monkeypatch)

        for _ in range(5):
            await agent.handle_message(json.dumps(server.peer.frame(
                "ping", timestamp=int(time.time()) + 312,
            )))

        out = capsys.readouterr().out
        assert out.count("CLOCK SKEW") == 1

    async def test_the_servers_own_skew_notice_is_logged_with_its_number(self, tmp_path, monkeypatch, capsys):
        """The Backend answers skewed frames with a typed `clock_skew` error.
        By this laptop's (wrong) clock that frame is skewed too, so it is
        refused like any other — but what it says still reaches the log."""
        mod, agent, server = await _connected(tmp_path, monkeypatch)

        await agent.handle_message(json.dumps(server.peer.frame(
            "error", error_type="clock_skew",
            error="Agent ABCDEF clock is 312 s behind the server's; sync the laptop's clock.",
            clock_offset_seconds=-312, timestamp=int(time.time()) + 312,
        )))

        out = capsys.readouterr().out
        assert "clock_skew" in out and "312 s" in out
        assert agent.ws.sent == []

    async def test_a_registration_without_a_secret_is_refused(self, tmp_path, monkeypatch, capsys):
        """With no session secret nothing from the server could ever be
        verified, so the agent must not come up pretending to be paired."""
        mod = load_agent_module(tmp_path, monkeypatch)
        monkeypatch.setattr(mod.websockets, "connect", lambda url, **kw: _opening([
            json.dumps({"type": "registered", "message": "ok", "session_token": "sess"}),
        ]))

        assert await mod.JarvisAgent().connect() is False

        assert "HMAC secret" in capsys.readouterr().out


class TestARequestIdRunsOnce:
    async def test_a_duplicate_execute_is_answered_from_the_ledger_not_run_again(self, tmp_path, monkeypatch):
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        marker = tmp_path / "ran.txt"
        command = _append_line(marker, mod)

        await agent.handle_message(server.text("execute", origin="human", command=command, request_id="same"))
        await agent.handle_message(server.text("execute", origin="human", command=command, request_id="same"))

        first, again = agent.ws.sent
        assert _lines(marker) == 1
        assert (first["type"], again["type"]) == ("result", "result")
        assert again["seq"] > first["seq"]
        assert _payload(again) == _payload(first)  # the same outcome, freshly signed

    async def test_a_duplicate_arriving_while_the_first_runs_gets_its_outcome(self, tmp_path, monkeypatch):
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        marker = tmp_path / "ran.txt"
        sleep_then_append = (
            f'ping -n 2 127.0.0.1 > nul & {_append_line(marker, mod)}'
            if mod.platform.system() == "Windows" else f'sleep 1; {_append_line(marker, mod)}'
        )

        first = asyncio.ensure_future(agent.handle_message(server.text("execute", origin="human", command=sleep_then_append, request_id="r")))
        await asyncio.sleep(0.2)
        await agent.handle_message(server.text("execute", origin="human", command=sleep_then_append, request_id="r"))
        await asyncio.wait_for(first, timeout=20)

        assert _lines(marker) == 1
        assert [f["type"] for f in agent.ws.sent] == ["result", "result"]

    async def test_a_duplicate_stream_is_answered_with_its_end_not_a_second_run(self, tmp_path, monkeypatch):
        mod, agent, server = await _connected(tmp_path, monkeypatch)
        marker = tmp_path / "ran.txt"

        await agent.handle_message(server.text("execute_stream", origin="human", command=_append_line(marker, mod), request_id="s"))
        await agent.handle_message(server.text("execute_stream", origin="human", command=_append_line(marker, mod), request_id="s"))

        assert _lines(marker) == 1
        assert [f["type"] for f in agent.ws.sent] == ["stream_end", "stream_end"]

    async def test_an_outcome_too_big_to_keep_answers_duplicate_instead(self, tmp_path, monkeypatch):
        mod, agent, server = await _connected(
            tmp_path, monkeypatch, setup=lambda m: setattr(m, "DEDUPE_MAX_OUTCOME_CHARS", 16),
        )
        marker = tmp_path / "ran.txt"

        await agent.handle_message(server.text("execute", origin="human", command=_append_line(marker, mod), request_id="big"))
        await agent.handle_message(server.text("execute", origin="human", command=_append_line(marker, mod), request_id="big"))

        first, again = agent.ws.sent
        assert _lines(marker) == 1
        assert first["type"] == "result"
        assert (again["type"], again["error_type"]) == ("error", "duplicate")
        assert again["request_id"] == "big"

    async def test_the_ledger_forgets_the_oldest_ids_once_it_is_full(self, tmp_path, monkeypatch):
        mod, agent, server = await _connected(
            tmp_path, monkeypatch, setup=lambda m: setattr(m, "DEDUPE_LEDGER_SIZE", 3),
        )
        marker = tmp_path / "ran.txt"
        command = _append_line(marker, mod)

        for request_id in ("a", "b", "c", "d"):
            await agent.handle_message(server.text("execute", origin="human", command=command, request_id=request_id))
        await agent.handle_message(server.text("execute", origin="human", command=command, request_id="a"))  # evicted by d

        assert _lines(marker) == 5

    async def test_a_request_without_an_id_is_not_ledgered(self, tmp_path, monkeypatch):
        """The heartbeat carries no request id; it is idempotent and repeats."""
        mod, agent, server = await _connected(tmp_path, monkeypatch)

        await agent.handle_message(server.text("ping"))
        await agent.handle_message(server.text("ping"))

        assert [f["type"] for f in agent.ws.sent] == ["pong", "pong"]

