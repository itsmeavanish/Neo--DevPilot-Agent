"""
Where redaction is applied on the server, checked at the real seams: the audit
row, every log record, and the mint sites whose values become known secrets.
SSE frames are covered by test_redact_sse.py, the pure helpers by
test_redact.py.

One rule runs through the file: a Device id is a public identifier and stays
readable — it is the attribution in every row — while a credential (a pairing
code, a phone session, a device token, a password in a command) never does.

Every secret here is a fake, low-entropy placeholder; scanner-shaped fixtures
are assembled at run time (tests/redaction_fixtures.py).
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jarvis.core.logging import get_logger
from jarvis.security.audit import audit_log
from jarvis.security.redact import REDACTED
from tests.redaction_fixtures import (
    FAKE_ROUTER_KEY,
    OPAQUE,
    PASSWORD,
    PEM,
    PEM_MASKED,
    UNSHAPED_KEY,
    WRONG_KEY,
    curl_user,
)
from tests.wire import SigningPeer

#: 6 hex chars, as `secrets.token_hex(3).upper()` mints them. A Device id.
DEVICE = "E69B43"


@pytest.fixture
def jarvis_logs(caplog):
    """jarvis loggers own a handler and never propagate, so caplog sees nothing
    unless propagation is switched on for them for the duration of a test —
    on the `jarvis` parent too, which setup_logging() also detaches."""
    loggers = [
        logger
        for name, logger in logging.Logger.manager.loggerDict.items()
        if name.startswith("jarvis") and isinstance(logger, logging.Logger)
    ]
    saved = [(logger, logger.propagate) for logger in loggers]
    for logger, _propagate in saved:
        logger.propagate = True
    yield caplog
    for logger, propagate in saved:
        logger.propagate = propagate


@pytest.fixture
def booted_app(fresh_data_dir, isolated_home):
    """Boots the real app against an isolated home: the lifespan runs (logging,
    key registration, migrations, tools, heartbeat)."""
    from jarvis.devices.agent_registry import get_agent_registry
    from jarvis.main import app

    # setup_logging() reconfigures the process-wide `jarvis` logger — its own
    # stdout handler, no propagation — which would blind caplog for every
    # test that runs after this one. Put it back exactly as it was.
    jarvis_root = logging.getLogger("jarvis")
    logging_before = (jarvis_root.handlers[:], jarvis_root.level, jarvis_root.propagate)
    # The heartbeat pings and sweeps whatever other suites left in the
    # singleton registry; those agents are theirs, not this test's.
    registry = get_agent_registry()
    agents_before = dict(registry.agents)

    with TestClient(app):
        yield

    registry.agents.clear()
    registry.agents.update(agents_before)
    jarvis_root.handlers[:] = logging_before[0]
    jarvis_root.setLevel(logging_before[1])
    jarvis_root.propagate = logging_before[2]


@pytest.fixture
def client():
    from jarvis.main import app

    return TestClient(app)


def _audit_rows(data_dir) -> list[dict]:
    lines = (data_dir / "audit.log").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]  # every row must still parse


def _say(logger_name: str, text: str) -> None:
    """Log through a jarvis logger so caplog can see it. get_logger() returns
    an adapter: propagation is a property of the logger underneath."""
    get_logger(logger_name)
    logger = logging.getLogger(logger_name)
    logger.propagate = True
    try:
        logger.warning("%s", text)
    finally:
        logger.propagate = False


class FakeWS:
    """Answers each execute like a laptop would, so the real request path runs."""

    def __init__(self, registry=None):
        self.registry = registry

    async def send_text(self, data):
        if self.registry is not None:
            message = json.loads(data)
            self.registry.handle_agent_response(DEVICE, {
                "request_id": message["request_id"],
                "type": "result",
                "stdout": "",
                "stderr": "",
                "exit_code": 0,
            })

    def close(self):  # not a coroutine on purpose: see test_error_closing
        pass


def _registered(registry, device_id=DEVICE, websocket=None):
    """A negotiated agent in `registry` — the handshake itself is covered by
    test_protocol_handshake.py; here it only needs to register."""
    from jarvis.devices import protocol

    return asyncio.run(registry.register_agent(
        device_id=device_id, hostname="LAPTOP-1", platform="Windows",
        websocket=websocket if websocket is not None else FakeWS(),
        protocol_version=protocol.PROTOCOL_VERSION, agent_version="test",
        capabilities=protocol.REQUEST_TYPES,
    ))


# ─────────────────────────────────────────────────────────────────────────────
# Audit rows: `json.dumps(redact_obj(row))` — redacted as a structure,
# serialised once.
# ─────────────────────────────────────────────────────────────────────────────


class TestAuditRows:
    def test_a_command_keeps_its_wording_and_loses_its_credentials(self, fresh_data_dir):
        command = f'-H "Authorization: Bearer {OPAQUE}" https://api.test/v1/models?key={FAKE_ROUTER_KEY}'
        audit_log("direct_execute", pairing_code=DEVICE, detail={"command": command, "timeout": 60}, success=True)

        (row,) = _audit_rows(fresh_data_dir)
        # The command is the evidence: its text stays, only the credentials go.
        assert row["detail"] == {
            "command": f'-H "Authorization: Bearer {REDACTED}" https://api.test/v1/models?key={REDACTED}',
            "timeout": 60,
        }
        assert row["action"] == "direct_execute"
        assert row["success"] is True

    def test_the_pairing_code_column_is_a_device_id_and_stays_readable(self, fresh_data_dir):
        audit_log("paired_shell_exec", pairing_code=DEVICE, detail={"exit_code": 0}, success=True)

        (row,) = _audit_rows(fresh_data_dir)
        assert row["pairing_code"] == DEVICE  # per-device attribution, not a secret

    def test_a_live_pairing_code_is_masked_because_it_is_registered(self, fresh_data_dir):
        from jarvis.api.v1.pairing import PairingManager

        manager = PairingManager()
        code, phone_id = manager.generate_pairing_code()
        try:
            audit_log("pairing_verified", pairing_code=code, detail={"ttl_seconds": 300}, success=True)

            (row,) = _audit_rows(fresh_data_dir)
            assert code not in json.dumps(row)
            assert row["pairing_code"] == REDACTED
        finally:
            manager.remove_session(phone_id)

    def test_a_credential_named_field_is_masked_whatever_it_looks_like(self, fresh_data_dir):
        token = "0a1b" * 16  # 64 hex chars, what secrets.token_hex(32) looks like
        audit_log(
            "agent_registration_denied",
            pairing_code=DEVICE,
            detail={"reason": "device token mismatch", "device_token": token, "device": DEVICE},
            success=False,
        )

        (row,) = _audit_rows(fresh_data_dir)
        assert row["detail"] == {"reason": "device token mismatch", "device_token": REDACTED, "device": DEVICE}

    def test_a_row_without_secrets_is_written_verbatim(self, fresh_data_dir):
        audit_log("tool_exec", detail={"tool": "list_directory", "risk": "MEDIUM", "token_count": 12}, success=None)

        (row,) = _audit_rows(fresh_data_dir)
        assert row == {
            "ts": row["ts"],
            "action": "tool_exec",
            "pairing_code": None,
            "success": None,
            "detail": {"tool": "list_directory", "risk": "MEDIUM", "token_count": 12},
        }

    def test_an_exception_in_the_detail_is_written_as_redacted_text(self, fresh_data_dir):
        # An object, not its text: json would write str(error) after redaction.
        error = RuntimeError(f"clone failed: https://alice:{PASSWORD}@h/r.git")
        audit_log("paired_shell_exec", pairing_code=DEVICE, detail={"error": error})

        (row,) = _audit_rows(fresh_data_dir)
        assert row["detail"] == {"error": "clone failed: https://alice:[REDACTED]@h/r.git"}

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (
                {"command": 'set "OPENAI_API_KEY=Lm1Lm1Lm1Lm1"\nset "PATH=%PATH%;C:\\tools"'},
                {"command": 'set "OPENAI_API_KEY=[REDACTED]"\nset "PATH=%PATH%;C:\\tools"'},
            ),
            (
                {"exit_code": 0, "duration_ms": 1250.5, "counts": [1, 2, 3], "max_tokens": 8000},
                {"exit_code": 0, "duration_ms": 1250.5, "counts": [1, 2, 3], "max_tokens": 8000},
            ),
            (
                {"output": "line1\nline2 é — \ttab \"quoted\" back\\slash"},
                {"output": "line1\nline2 é — \ttab \"quoted\" back\\slash"},
            ),
            ({"output": PEM}, {"output": PEM_MASKED}),  # a fence is a shape; the fences stay
        ],
        ids=["escaped-quotes-and-newlines", "numbers", "unicode-and-escapes", "pem"],
    )
    def test_whatever_the_payload_the_row_still_loads(self, fresh_data_dir, payload, expected):
        audit_log("tool_exec", detail=payload)

        (row,) = _audit_rows(fresh_data_dir)  # json.loads: a corrupted row fails here
        assert row["detail"] == expected


# ─────────────────────────────────────────────────────────────────────────────
# One logging.Filter on every jarvis logger — no call site wraps its own text.
# ─────────────────────────────────────────────────────────────────────────────


class TestEveryLogRecordIsRedacted:
    def test_the_command_log_keeps_the_command_and_drops_the_password(self, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        _registered(registry, websocket=FakeWS(registry))
        jarvis_logs.clear()

        asyncio.run(registry.send_command_to_agent(DEVICE, curl_user(f"alice:{PASSWORD}"), timeout=5))

        assert PASSWORD not in jarvis_logs.text
        # The command itself is the evidence and stays readable, Device id too.
        assert f"AUDIT LOG | Target: {DEVICE} | Command: {curl_user('alice:[REDACTED]')}" in jarvis_logs.text

    def test_device_ids_stay_readable_for_attribution(self, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        _registered(registry)
        registry.unregister_agent(DEVICE)

        assert f"Agent registered: LAPTOP-1 ({DEVICE}) on Windows" in jarvis_logs.text
        assert f"Agent unregistered: {DEVICE}" in jarvis_logs.text

    def test_reregistering_names_the_superseded_device(self, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        _registered(registry)
        jarvis_logs.clear()
        _registered(registry)  # same device connects again

        assert f"Agent {DEVICE} re-registered: superseding its previous connection" in jarvis_logs.text

    def test_a_logger_created_tomorrow_is_covered_too(self, jarvis_logs):
        _say("jarvis.test.brand_new", f"clone failed for https://alice:{PASSWORD}@h/r.git")

        assert PASSWORD not in jarvis_logs.text
        assert "clone failed for https://alice:[REDACTED]@h/r.git" in jarvis_logs.text

    def test_a_traceback_is_redacted(self, jarvis_logs):
        get_logger("jarvis.test.traceback")
        logger = logging.getLogger("jarvis.test.traceback")
        logger.propagate = True
        try:
            raise RuntimeError(f"remote rejected https://alice:{PASSWORD}@h/r.git")
        except RuntimeError:
            logger.exception("Clone failed")
        finally:
            logger.propagate = False

        assert PASSWORD not in jarvis_logs.text
        assert "RuntimeError: remote rejected https://alice:[REDACTED]@h/r.git" in jarvis_logs.text

    def test_the_stale_sweep_still_names_its_devices(self, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        agent = _registered(registry)
        agent.registered_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

        assert registry.sweep_stale_agents(max_silence_seconds=120) == [DEVICE]
        assert f"Marked stale agents offline: {DEVICE}" in jarvis_logs.text


class TestStartupInstallsTheFilterAndTheKeys:
    """The lifespan configures logging — so that is where uvicorn's loggers get
    the filter, and where the configured keys become known values."""

    @pytest.fixture
    def router_key(self, monkeypatch):
        """A FreeLLM key from the environment, set before the app boots."""
        from jarvis.config import get_settings

        monkeypatch.setenv("JARVIS_FREELLM_API_KEY", UNSHAPED_KEY)
        get_settings.cache_clear()
        yield UNSHAPED_KEY
        get_settings.cache_clear()

    def test_uvicorn_access_log_masks_the_query_key(self, booted_app, caplog):
        # Outside uvicorn's own config the access logger has no level: give it
        # the one uvicorn gives it.
        caplog.set_level(logging.INFO, logger="uvicorn.access")
        logging.getLogger("uvicorn.access").info(
            '%s - "WebSocket %s" [accepted]', "127.0.0.1:1", f"/api/v1/ws/agents/{DEVICE}?api_key={UNSHAPED_KEY}"
        )

        assert UNSHAPED_KEY not in caplog.text
        assert f"/api/v1/ws/agents/{DEVICE}?api_key={REDACTED}" in caplog.text

    def test_configured_keys_are_masked_wherever_they_appear(
        self, with_admin_key, admin_key, router_key, fresh_data_dir, booted_app, jarvis_logs
    ):
        _say("jarvis.test.startup", f"checking {admin_key} against {router_key}")
        audit_log("startup_check", detail={"admin": admin_key, "freellm": router_key})

        assert admin_key not in jarvis_logs.text
        assert router_key not in jarvis_logs.text
        assert f"checking {REDACTED} against {REDACTED}" in jarvis_logs.text
        (row,) = _audit_rows(fresh_data_dir)
        assert row["detail"] == {"admin": REDACTED, "freellm": REDACTED}

    def test_a_key_saved_at_runtime_is_masked_from_then_on(
        self, client, with_admin_key, admin_key, isolated_home, jarvis_logs
    ):
        response = client.post(
            "/project/ai/keys",
            json={"freellm_api_key": UNSHAPED_KEY, "freellm_api_url": "https://router.example/v1"},
            headers={"X-API-Key": admin_key},
        )
        assert response.status_code == 200

        _say("jarvis.test.runtime_key", f"calling the Router with {UNSHAPED_KEY}")
        assert UNSHAPED_KEY not in jarvis_logs.text
        assert f"calling the Router with {REDACTED}" in jarvis_logs.text


# ─────────────────────────────────────────────────────────────────────────────
# Pairing log lines: the code and its phone session are registered as they
# are minted; main's wording is unchanged, the filter does the masking.
# ─────────────────────────────────────────────────────────────────────────────


class TestPairingLogLines:
    def test_a_live_code_and_its_phone_session_are_never_logged(self, jarvis_logs):
        from jarvis.api.v1.pairing import PairingManager

        manager = PairingManager()
        code, phone_id = manager.generate_pairing_code()
        try:
            assert code not in jarvis_logs.text
            assert phone_id not in jarvis_logs.text
            assert f"Generated pairing code {REDACTED} for phone {REDACTED}" in jarvis_logs.text

            jarvis_logs.clear()
            assert manager.verify_pairing_code(code) == phone_id
            assert phone_id not in jarvis_logs.text
            assert f"Pairing verified for phone {REDACTED}" in jarvis_logs.text
        finally:
            jarvis_logs.clear()
            manager.remove_session(phone_id)

        assert phone_id not in jarvis_logs.text
        assert code not in jarvis_logs.text
        assert f"Removed pairing session for phone {REDACTED}" in jarvis_logs.text

    def test_an_invalid_attempt_logs_no_value(self, jarvis_logs):
        from jarvis.api.v1.pairing import PairingManager

        assert PairingManager().verify_pairing_code("A1B2C3D4") is None

        assert "A1B2C3D4" not in jarvis_logs.text
        assert "Invalid pairing code" in jarvis_logs.text

    def test_an_expired_code_is_not_logged(self, jarvis_logs):
        from jarvis.api.v1.pairing import PairingManager

        manager = PairingManager()
        code, phone_id = manager.generate_pairing_code()
        manager.sessions[phone_id].expires_at = (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        ).isoformat()
        jarvis_logs.clear()

        assert manager.verify_pairing_code(code) is None

        assert code not in jarvis_logs.text
        assert f"Pairing code expired: {REDACTED}" in jarvis_logs.text

    def test_the_phone_websocket_lines_mask_the_phone_session(self, client, no_admin_key, jarvis_logs):
        from jarvis.api.v1.pairing import get_pairing_manager

        manager = get_pairing_manager()  # a module-level singleton: clean up below
        code, phone_id = manager.generate_pairing_code()
        manager.verify_pairing_code(code)
        try:
            with client.websocket_connect(f"/api/v1/pairing/ws/phone/{phone_id}") as ws:
                assert json.loads(ws.receive_text())["type"] == "connected"

            assert phone_id not in jarvis_logs.text
            assert f"Phone connected: {REDACTED}" in jarvis_logs.text
            assert f"Phone disconnected: {REDACTED}" in jarvis_logs.text
        finally:
            manager.remove_session(phone_id)

    def test_a_rejected_phone_websocket_masks_the_phone_session(self, client, with_admin_key, jarvis_logs):
        from jarvis.api.v1.pairing import get_pairing_manager

        manager = get_pairing_manager()
        _code, phone_id = manager.generate_pairing_code()
        try:
            with client.websocket_connect(f"/api/v1/pairing/ws/phone/{phone_id}") as ws:
                with pytest.raises(Exception):  # closed 1008
                    ws.receive_text()

            assert phone_id not in jarvis_logs.text
            assert f"Rejected phone WebSocket {REDACTED}: missing-api-key" in jarvis_logs.text
        finally:
            manager.remove_session(phone_id)

    def test_listing_does_not_hand_out_live_codes(self, client, no_admin_key, fresh_data_dir):
        from jarvis.api.v1.pairing import get_pairing_manager

        manager = get_pairing_manager()
        code, phone_id = manager.generate_pairing_code()
        try:
            response = client.get("/api/v1/pairing/sessions")

            assert response.status_code == 200
            assert code not in response.text
            # The manager is a module-level singleton that other suites leave
            # sessions in: find ours by phone id, and hold every listed
            # session to the same rule.
            sessions = response.json()
            (mine,) = [s for s in sessions if s["phone_id"] == phone_id]
            assert mine["pairing_code"] == REDACTED
            assert mine["verified"] is False
            assert {s["pairing_code"] for s in sessions} == {REDACTED}
        finally:
            manager.remove_session(phone_id)


# ─────────────────────────────────────────────────────────────────────────────
# The register path in agent_ws.py, driven through the real endpoint
# ─────────────────────────────────────────────────────────────────────────────


def _register(ws, token=None):
    """Send a protocol-3 register message and return the server's reply."""
    message = {
        "type": "register", "hostname": "LAPTOP-1", "platform": "Windows",
        "protocol_version": 3, "agent_version": "test", "capabilities": ["ping"],
    }
    if token:
        message["device_token"] = token
    ws.send_text(json.dumps(message))
    return json.loads(ws.receive_text())


class TestAgentWebSocketLogLines:
    def test_connect_and_disconnect_name_the_device(self, client, no_admin_key, jarvis_logs):
        with client.websocket_connect("/api/v1/ws/agents/e69b43") as ws:
            assert _register(ws)["type"] == "registered"

        # The path as typed, and the Device id in its canonical form.
        assert f"Agent connection attempt: {DEVICE} (path='e69b43')" in jarvis_logs.text
        assert f"Agent disconnected: {DEVICE}" in jarvis_logs.text

    def test_denied_registration_names_the_device_and_no_secret(
        self, client, no_admin_key, fresh_data_dir, jarvis_logs
    ):
        from jarvis.devices import device_credentials

        device_credentials.enroll(DEVICE, "LAPTOP-1")  # pinned: the code alone is no longer enough
        jarvis_logs.clear()
        with client.websocket_connect("/api/v1/ws/agents/E69B43") as ws:
            ws.send_text(json.dumps({
                "type": "register", "hostname": "IMPOSTOR", "platform": "Windows",
                "protocol_version": 3, "agent_version": "test", "capabilities": ["ping"],
            }))
            assert json.loads(ws.receive_text())["type"] == "registration_denied"

        assert f"Rejected registration for {DEVICE}: device-token-mismatch" in jarvis_logs.text
        # The denial is audited too: the row still says which laptop, and carries no token.
        (row,) = _audit_rows(fresh_data_dir)
        assert row["action"] == "agent_registration_denied"
        assert row["pairing_code"] == DEVICE
        assert row["success"] is False

    def test_missing_api_key_rejection_names_the_device(self, client, with_admin_key, jarvis_logs):
        with client.websocket_connect("/api/v1/ws/agents/E69B43") as ws:
            ws.send_text(json.dumps({"type": "register", "hostname": "LAPTOP-1", "platform": "Windows"}))
            with pytest.raises(Exception):  # closed 1008
                ws.receive_text()

        assert f"Rejected agent WebSocket {DEVICE}: missing-api-key" in jarvis_logs.text

    def test_a_wrong_api_key_is_never_logged(self, client, with_admin_key, jarvis_logs):
        with client.websocket_connect(f"/api/v1/ws/agents/E69B43?api_key={WRONG_KEY}") as ws:
            with pytest.raises(Exception):  # closed 1008
                ws.receive_text()

        assert WRONG_KEY not in jarvis_logs.text
        assert f"Rejected agent WebSocket {DEVICE}: invalid-api-key" in jarvis_logs.text

    def test_error_text_from_the_laptop_is_redacted(self, client, no_admin_key, jarvis_logs):
        with client.websocket_connect("/api/v1/ws/agents/E69B43") as ws:
            # Signed, as the Laptop Agent sends it — an unsigned frame is
            # dropped by the gate before it reaches any log line (#24).
            SigningPeer(_register(ws)).send(
                ws, "error", error=f"git push failed for https://alice:{PASSWORD}@h/r.git",
            )

        assert PASSWORD not in jarvis_logs.text
        assert "Agent error from LAPTOP-1: git push failed for https://alice:[REDACTED]@h/r.git" in jarvis_logs.text

    def test_the_devices_own_token_never_reaches_the_log(self, client, no_admin_key, jarvis_logs):
        from jarvis.devices import device_credentials

        token = device_credentials.enroll(DEVICE, "LAPTOP-1")
        try:
            with client.websocket_connect("/api/v1/ws/agents/E69B43") as ws:
                registered = _register(ws, token)
                assert registered["type"] == "registered"
                SigningPeer(registered).send(ws, "error", error=f"auth failed for {token}")

            assert token not in jarvis_logs.text
            assert f"Agent error from LAPTOP-1: auth failed for {REDACTED}" in jarvis_logs.text
        finally:
            device_credentials.remove(DEVICE)


# ─────────────────────────────────────────────────────────────────────────────
# Mint sites: a value the server issues is registered where it is issued
# ─────────────────────────────────────────────────────────────────────────────


class TestMintedSecretsBecomeKnown:
    def _assert_masked_everywhere(self, secret: str, fresh_data_dir, jarvis_logs):
        _say("jarvis.test.mint", f"saw {secret} in a message")
        audit_log("mint_check", detail={"note": f"saw {secret}"})

        assert secret not in jarvis_logs.text
        assert f"saw {REDACTED} in a message" in jarvis_logs.text
        (row,) = _audit_rows(fresh_data_dir)[-1:]  # a test may mint more than one
        assert row["detail"] == {"note": f"saw {REDACTED}"}

    def test_phone_session_token(self, fresh_data_dir, jarvis_logs):
        from jarvis.storage import Database, PhoneSessionRepository

        issued = PhoneSessionRepository(Database(fresh_data_dir / "jarvis.db")).create(
            DEVICE, ttl=timedelta(hours=1)
        )

        self._assert_masked_everywhere(issued.token, fresh_data_dir, jarvis_logs)

    def test_device_token(self, fresh_data_dir, jarvis_logs):
        from jarvis.devices import device_credentials

        token = device_credentials.enroll(DEVICE, "LAPTOP-1")

        self._assert_masked_everywhere(token, fresh_data_dir, jarvis_logs)

    def test_session_token(self, with_admin_key, fresh_data_dir, jarvis_logs):
        from jarvis.security.session_token import mint_session_token

        self._assert_masked_everywhere(mint_session_token(DEVICE), fresh_data_dir, jarvis_logs)

    def test_agent_session_token_and_hmac_secret(self, fresh_data_dir, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        agent = _registered(registry)
        try:
            self._assert_masked_everywhere(agent.session_token, fresh_data_dir, jarvis_logs)
            jarvis_logs.clear()
            self._assert_masked_everywhere(agent.hmac_secret, fresh_data_dir, jarvis_logs)
        finally:
            registry.unregister_agent(DEVICE)

    def test_github_token_while_it_is_stored(self, fresh_data_dir, jarvis_logs):
        from jarvis.auth import github_token_store

        github_token_store.save_github_token(UNSHAPED_KEY, "octocat")
        try:
            self._assert_masked_everywhere(UNSHAPED_KEY, fresh_data_dir, jarvis_logs)
        finally:
            github_token_store.clear_github_token()

    def test_a_secret_stops_being_masked_once_its_session_ends(self, jarvis_logs):
        from jarvis.devices.agent_registry import AgentRegistry

        registry = AgentRegistry()
        agent = _registered(registry)
        registry.unregister_agent(DEVICE)
        jarvis_logs.clear()

        _say("jarvis.test.ended", f"old connection used {agent.session_token}")

        assert agent.session_token in jarvis_logs.text  # dead: the registry must not grow forever
