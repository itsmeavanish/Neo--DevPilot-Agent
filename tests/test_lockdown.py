"""
Lockdown boundary tests (#18): the server-wide LLM key is admin-only to
change, the session-token signer refuses to sign without a real secret, and
no fallback secret ships in the source.
"""

import json
import os
from pathlib import Path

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


# ─────────────────────────────────────────────────────────────────────────────
# Session-token signer — no secret, no signature
# ─────────────────────────────────────────────────────────────────────────────

class TestSessionTokenSigner:
    def test_refuses_to_mint_without_a_configured_secret(self, no_api_key):
        from jarvis.security.session_token import SigningSecretNotConfigured, mint_session_token

        with pytest.raises(SigningSecretNotConfigured) as excinfo:
            mint_session_token("ABC123")

        assert "JARVIS_API_KEY" in str(excinfo.value)

    def test_token_only_verifies_under_the_secret_it_was_minted_with(self, monkeypatch, with_api_key):
        """There is no public default: a signature is worth nothing unless the
        server holds the exact secret it was made with."""
        from jarvis.security.session_token import mint_session_token, verify_session_token

        token = mint_session_token("ABC123")
        assert verify_session_token(token) == {"pairing_code": "ABC123"}

        monkeypatch.delenv("JARVIS_API_KEY")
        get_settings.cache_clear()
        assert verify_session_token(token) is None

        monkeypatch.setenv("JARVIS_API_KEY", "a-different-owner-key")
        get_settings.cache_clear()
        assert verify_session_token(token) is None

    def test_replayed_signature_over_a_different_payload_is_rejected(self, with_api_key):
        """The signature covers the payload, so a real token cannot be
        re-targeted at another device."""
        import base64
        import time

        from jarvis.security.session_token import mint_session_token, verify_session_token

        token = mint_session_token("ABC123")
        body, sig = token.rsplit(".", 1)
        forged_payload = json.dumps({"p": "OTHER1", "exp": int(time.time()) + 600}, separators=(",", ":"))
        other_body = base64.urlsafe_b64encode(forged_payload.encode()).decode().rstrip("=")

        assert verify_session_token(f"{other_body}.{sig}") is None


class TestSessionRoute:
    def _agent_online(self, code):
        from jarvis.devices.agent_registry import get_agent_registry
        get_agent_registry().register_agent(code, "MY-LAPTOP", "Windows", websocket=object())

    def test_mint_refused_with_503_when_no_secret_is_configured(self, client, no_api_key):
        self._agent_online("ABC123")

        resp = client.post("/api/v1/autonomous/session", json={"pairing_code": "ABC123"})

        assert resp.status_code == 503
        assert "JARVIS_API_KEY" in resp.json()["detail"]

    def test_owner_gets_a_verifiable_token(self, client, with_api_key):
        self._agent_online("ABC123")
        headers = {"X-API-Key": "test-secret-key-123"}

        minted = client.post("/api/v1/autonomous/session", json={"pairing_code": "ABC123"}, headers=headers)

        assert minted.status_code == 200
        verified = client.post(
            "/api/v1/autonomous/session/verify", json={"token": minted.json()["token"]}, headers=headers
        )
        assert verified.status_code == 200
        assert verified.json()["pairing_code"] == "ABC123"


# ─────────────────────────────────────────────────────────────────────────────
# No committed fallback secrets
# ─────────────────────────────────────────────────────────────────────────────

REPO_ROOT = Path(__file__).resolve().parents[1]
SKIPPED_DIRS = {"__pycache__", "node_modules", "data", ".git"}
TEXT_SUFFIXES = {".py", ".yml", ".yaml", ".json", ".toml", ".sql", ".sh", ".bat", ".txt", ".md"}


def _source_files(*roots, suffixes=TEXT_SUFFIXES, names=frozenset({".env", ".env.example"})):
    """Every text source file under `roots`, pruning build/dependency dirs
    (Frontend/node_modules is a junction into the shared install — never
    walked). These are the places a default secret could be committed."""
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT / root):
            dirnames[:] = [d for d in dirnames if d not in SKIPPED_DIRS and not d.startswith(".")]
            for name in filenames:
                path = Path(dirpath) / name
                if path.suffix in suffixes or name in names:
                    yield path


def _files_containing(literal, *roots, **kwargs):
    return [
        path.relative_to(REPO_ROOT).as_posix()
        for path in _source_files(*roots, **kwargs)
        if literal in path.read_text(encoding="utf-8", errors="ignore")
    ]


class TestNoFallbackSecrets:
    @pytest.mark.parametrize("literal", ["jarvis-dev-insecure-change-me", "jarvis_secret"])
    def test_retired_default_secret_is_gone(self, literal):
        offenders = _files_containing(literal, "src", "docker")

        assert offenders == [], f"{literal!r} is a public default, not a secret"

    def test_database_url_has_no_default(self, monkeypatch):
        from jarvis.config import Settings

        monkeypatch.delenv("JARVIS_DATABASE_URL", raising=False)

        assert Settings(_env_file=None).database_url is None


class TestPhoneAppNeverFetchesTheRouterKey:
    def test_no_app_code_path_calls_the_retired_device_key_route(self):
        offenders = _files_containing(
            "device-key", "Frontend", suffixes={".ts", ".tsx", ".js"}, names=frozenset()
        )

        assert offenders == [], "the Router no longer serves its key to devices"


class TestLLMKeySource:
    def test_missing_key_is_reported_as_not_configured(self, monkeypatch, no_api_key):
        """No shipped key: the client refuses with a clear message rather than
        silently authenticating with some default."""
        import asyncio

        from jarvis.config import Settings
        from jarvis.core.exceptions import LLMConnectionError
        from jarvis.llm.providers.freellm import FreeLLMClient

        monkeypatch.delenv("JARVIS_FREELLM_API_KEY", raising=False)
        get_settings.cache_clear()

        assert Settings(_env_file=None).freellm_api_key == ""

        client = FreeLLMClient()
        assert client.api_key == ""
        assert asyncio.run(client.is_available()) is False
        with pytest.raises(LLMConnectionError, match="not configured"):
            asyncio.run(client.chat([{"role": "user", "content": "hi"}]))
