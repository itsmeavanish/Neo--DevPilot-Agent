"""
Lockdown boundary tests (#18): the server-wide LLM key is admin-only to
change, the session-token signer refuses to sign without a real secret, and
no fallback secret ships in the source.
"""

import json

import pytest
from fastapi.testclient import TestClient

import jarvis.runtime_llm as runtime_llm
from jarvis.config import get_settings


@pytest.fixture()
def isolated_home(fresh_data_dir, monkeypatch):
    """`~/.jarvis` points at the same temp dir as the data dir, so the runtime
    LLM config written by POST /project/ai/keys never touches the real one
    and the developer's real overrides never leak into the test."""
    monkeypatch.setenv("USERPROFILE", str(fresh_data_dir))
    monkeypatch.setenv("HOME", str(fresh_data_dir))
    runtime_file = fresh_data_dir / ".jarvis" / "llm_runtime.json"
    monkeypatch.setattr(runtime_llm, "_CONFIG_PATH", runtime_file)
    get_settings.cache_clear()
    yield runtime_file
    get_settings.cache_clear()


@pytest.fixture()
def client():
    from jarvis.main import app
    return TestClient(app)


# ─────────────────────────────────────────────────────────────────────────────
# POST /project/ai/keys — admin-only mutation of the server-wide LLM key
# ─────────────────────────────────────────────────────────────────────────────

ATTACKER_BODY = {
    "freellm_api_key": "attacker-controlled-key",
    "freellm_api_url": "https://attacker.example/v1",
}


class TestAIKeysAdminGate:
    def test_refuses_when_no_api_key_is_configured(self, client, no_api_key, isolated_home):
        resp = client.post("/project/ai/keys", json=ATTACKER_BODY)

        assert resp.status_code == 503
        assert "JARVIS_API_KEY" in resp.json()["detail"]
        assert not isolated_home.exists()

    def test_anonymous_caller_refused_when_an_api_key_is_configured(self, client, with_api_key, isolated_home):
        resp = client.post("/project/ai/keys", json=ATTACKER_BODY)

        assert resp.status_code == 401
        assert not isolated_home.exists()

    def test_wrong_key_refused(self, client, with_api_key, isolated_home):
        resp = client.post(
            "/project/ai/keys", json=ATTACKER_BODY, headers={"X-API-Key": "not-the-admin-key"}
        )

        assert resp.status_code == 403
        assert not isolated_home.exists()

    def test_owner_can_set_the_key(self, client, with_api_key, isolated_home):
        resp = client.post(
            "/project/ai/keys",
            json={"freellm_api_key": "freellmapi-owner-key", "freellm_api_url": "https://router.example/v1"},
            headers={"X-API-Key": "test-secret-key-123"},
        )

        assert resp.status_code == 200
        assert resp.json()["freellm_configured"] is True
        saved = json.loads(isolated_home.read_text(encoding="utf-8"))
        assert saved["freellm_api_key"] == "freellmapi-owner-key"

    def test_provider_status_stays_readable_without_an_api_key(self, client, no_api_key):
        resp = client.get("/project/ai/providers")

        assert resp.status_code == 200
        assert resp.json()["providers"]["freellm"]["available"] is False
