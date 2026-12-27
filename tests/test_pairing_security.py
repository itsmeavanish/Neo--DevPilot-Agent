"""
Phase 0 security boundary tests: pairing/device-token auth, WS API-key gate,
phone↔device binding, CORS/docs lockdown.
"""

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jarvis.config import get_settings


@pytest.fixture()
def fresh_data_dir(tmp_path, monkeypatch):
    """Point the data dir at a temp dir via env (pydantic-settings reads env,
    not monkeypatched class attrs) so credential files never leak into ./data."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture()
def no_api_key(monkeypatch, fresh_data_dir):
    monkeypatch.delenv("JARVIS_API_KEY", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def with_api_key(monkeypatch, fresh_data_dir):
    monkeypatch.setenv("JARVIS_API_KEY", "test-secret-key-123")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def client():
    from jarvis.main import app
    return TestClient(app)


# ─────────────────────────────────────────────────────────────────────────────
# Device credentials store
# ─────────────────────────────────────────────────────────────────────────────

class TestDeviceCredentials:
    def test_enroll_then_verify_roundtrip(self, fresh_data_dir):
        from jarvis.devices import device_credentials as dc
        token = dc.enroll("abc123", "LAPTOP-1")
        assert dc.known("ABC123")           # case-insensitive
        assert dc.verify("abc123", token)
        assert not dc.verify("abc123", "wrong-token")
        assert not dc.verify("other", token)

    def test_credentials_store_never_contains_plaintext(self, fresh_data_dir):
        from jarvis.devices import device_credentials as dc
        token = dc.enroll("deadbeef", "LAPTOP-2")
        # The store is the SQLite file (#20). Read it raw: the token must appear
        # nowhere in it, and the device must have a written entry holding a
        # hash in its place. (Matching the column name alone would pass on an
        # empty store.)
        raw = (fresh_data_dir / "jarvis.db").read_bytes()
        assert token.encode() not in raw
        with closing(sqlite3.connect(fresh_data_dir / "jarvis.db")) as conn:
            entry = conn.execute(
                "SELECT token_hash FROM device_credentials WHERE device_id = 'DEADBEEF'"
            ).fetchone()
        assert entry is not None
        [stored] = entry
        assert stored != token
        assert len(stored) == 64 and set(stored) <= set("0123456789abcdef")
        # And that entry is what authorises the token — not anything one
        # character away from it.
        assert dc.verify("deadbeef", token)
        assert not dc.verify("deadbeef", token[:-1] + ("0" if token[-1] != "0" else "1"))

    def test_remove(self, fresh_data_dir):
        from jarvis.devices import device_credentials as dc
        dc.enroll("cafe01", "LAPTOP-3")
        assert dc.remove("CAFE01")
        assert not dc.known("cafe01")
        assert not dc.remove("cafe01")

    def test_verify_empty_token_fails(self, fresh_data_dir):
        from jarvis.devices import device_credentials as dc
        dc.enroll("bee00", "LAPTOP-4")
        assert not dc.verify("bee00", "")
        assert not dc.verify("bee00", None)


# ─────────────────────────────────────────────────────────────────────────────
# Agent WebSocket: API-key gate + device-token registration gate
# ─────────────────────────────────────────────────────────────────────────────

def _register_msg(token=None):
    """A protocol-3 register message (the handshake is covered in
    test_protocol_handshake.py; here it only needs to negotiate)."""
    msg = {
        "type": "register",
        "hostname": "TEST-LAPTOP",
        "platform": "Windows",
        "protocol_version": 3,
        "agent_version": "test",
        "capabilities": ["ping"],
    }
    if token:
        msg["device_token"] = token
    return msg


class TestAgentWebSocketAuth:
    def test_missing_api_key_rejected_when_configured(self, client, with_api_key, fresh_data_dir):
        with client.websocket_connect("/api/v1/ws/agents/AA11BB") as ws:
            ws.send_text(json.dumps(_register_msg()))
            with pytest.raises(Exception):
                ws.receive_text()

    def test_wrong_api_key_rejected(self, client, with_api_key, fresh_data_dir):
        with client.websocket_connect(
            "/api/v1/ws/agents/AA11BB?api_key=not-the-key"
        ) as ws:
            ws.send_text(json.dumps(_register_msg()))
            with pytest.raises(Exception):
                ws.receive_text()

    def test_correct_api_key_registers(self, client, with_api_key, fresh_data_dir):
        with client.websocket_connect(
            "/api/v1/ws/agents/AA11BB?api_key=test-secret-key-123"
        ) as ws:
            ws.send_text(json.dumps(_register_msg()))
            resp = json.loads(ws.receive_text())
            assert resp["type"] == "registered"
            assert resp["device_token"]  # fresh enrollment issues a token


class TestAgentDeviceTokenGate:
    def test_known_device_without_token_denied(self, client, no_api_key, fresh_data_dir):
        from jarvis.devices import device_credentials as dc
        token = dc.enroll("CC22DD", "LAPTOP-A")
        with client.websocket_connect("/api/v1/ws/agents/CC22DD") as ws:
            ws.send_text(json.dumps(_register_msg()))  # no token presented
            resp = json.loads(ws.receive_text())
            assert resp["type"] == "registration_denied"
            assert resp["reason"] == "device-token-mismatch"

    def test_known_device_with_wrong_token_denied(self, client, no_api_key, fresh_data_dir):
        from jarvis.devices import device_credentials as dc
        dc.enroll("CC22DD", "LAPTOP-A")
        with client.websocket_connect("/api/v1/ws/agents/CC22DD") as ws:
            ws.send_text(json.dumps(_register_msg(token="attacker-guess")))
            resp = json.loads(ws.receive_text())
            assert resp["type"] == "registration_denied"

    def test_known_device_with_right_token_registers_no_new_token(
        self, client, no_api_key, fresh_data_dir
    ):
        from jarvis.devices import device_credentials as dc
        token = dc.enroll("CC22DD", "LAPTOP-A")
        with client.websocket_connect("/api/v1/ws/agents/CC22DD") as ws:
            ws.send_text(json.dumps(_register_msg(token=token)))
            resp = json.loads(ws.receive_text())
            assert resp["type"] == "registered"
            assert "device_token" not in resp  # never reissued

    def test_unknown_device_enrolls_and_gets_token(self, client, no_api_key, fresh_data_dir):
        from jarvis.devices import device_credentials as dc
        assert not dc.known("EE33FF")
        with client.websocket_connect("/api/v1/ws/agents/EE33FF") as ws:
            ws.send_text(json.dumps(_register_msg()))
            resp = json.loads(ws.receive_text())
            assert resp["type"] == "registered"
            assert dc.verify("EE33FF", resp["device_token"])

    def test_attacker_cannot_steal_established_session(self, client, no_api_key, fresh_data_dir):
        """The killer scenario: legit laptop enrolled, attacker with the bare
        code tries to take over — denied."""
        from jarvis.devices import device_credentials as dc
        dc.enroll("EE33FF", "REAL-LAPTOP")
        with client.websocket_connect("/api/v1/ws/agents/EE33FF") as ws:
            # A valid protocol-3 handshake with someone else's hostname, no token.
            ws.send_text(json.dumps({**_register_msg(), "hostname": "ATTACKER", "platform": "Linux"}))
            resp = json.loads(ws.receive_text())
            assert resp["type"] == "registration_denied"
            assert resp["reason"] == "device-token-mismatch"


# ─────────────────────────────────────────────────────────────────────────────
# Phone pairing: device binding
# ─────────────────────────────────────────────────────────────────────────────

class TestPhoneDeviceBinding:
    def _verified_session(self):
        from jarvis.api.v1.pairing import get_pairing_manager
        m = get_pairing_manager()
        code, phone_id = m.generate_pairing_code()
        assert m.verify_pairing_code(code) == phone_id
        return m, phone_id, code

    def test_execute_on_foreign_device_denied(self, client, no_api_key):
        m, phone_id, own_code = self._verified_session()
        resp = client.post(
            f"/api/v1/pairing/devices/OTHER01/execute?phone_id={phone_id}",
            json={"device_id": "OTHER01", "command": "echo hi"},
        )
        assert resp.status_code == 403

    def test_devices_list_only_shows_own_laptop(self, client, no_api_key):
        from jarvis.devices.agent_registry import get_agent_registry
        m, phone_id, own_code = self._verified_session()
        # Two agents online: the phone's own + someone else's
        reg = get_agent_registry()

        def register(device_id, hostname, platform):
            asyncio.run(reg.register_agent(
                device_id=device_id, hostname=hostname, platform=platform, websocket=object(),
                protocol_version=3, agent_version="test", capabilities=["ping"],
            ))

        register(own_code, "MY-LAPTOP", "Windows")
        register("ZZZZ99", "FOREIGN", "Linux")
        resp = client.get(f"/api/v1/pairing/devices?phone_id={phone_id}")
        assert resp.status_code == 200
        devices = resp.json()["devices"]
        assert [d["device_id"] for d in devices] == [own_code.upper()]


# ─────────────────────────────────────────────────────────────────────────────
# Lockdown surface
# ─────────────────────────────────────────────────────────────────────────────


def _route_paths(routes) -> set:
    """Every mounted path, walking into nested routers. Newer FastAPI wraps a
    lazily-included router in an `_IncludedRouter` that has `.routes` but no
    `.path`, so a plain `{r.path for r in app.routes}` raises there."""
    paths = set()
    for r in routes:
        path = getattr(r, "path", None)
        if path is not None:
            paths.add(path)
        paths |= _route_paths(getattr(r, "routes", None) or [])
    return paths


class TestLockdown:
    def test_rce_routes_gone(self, client, no_api_key):
        for path in [
            "/system/run", "/git/run",
            "/project/read", "/project/write", "/project/list",
            "/project/search", "/project/info",
            "/vscode/open", "/project/launch",
        ]:
            resp = client.post(path, json={})
            assert resp.status_code == 404, f"{path} should not exist"

    def test_docs_disabled_when_api_key_configured(self, with_api_key):
        from jarvis.config import get_settings
        from jarvis.main import create_app
        app = create_app()
        paths = _route_paths(app.routes)
        assert "/docs" not in paths
        assert "/openapi.json" not in paths

    def test_docs_enabled_in_open_dev_mode(self, no_api_key):
        from jarvis.main import create_app
        app = create_app()
        paths = _route_paths(app.routes)
        assert "/docs" in paths

    def test_ssh_credential_store_removed(self):
        """universal_controller (SSH-credential store with the old
        default-jarvis-key Fernet fallback) was deleted entirely in Phase 3
        — no phone-app flow or mounted route referenced it."""
        import importlib
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("jarvis.devices.universal_controller")
