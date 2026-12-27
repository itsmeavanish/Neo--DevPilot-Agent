"""
Lockdown boundary tests (#18): the server-wide LLM key is admin-only to
change, the session-token signer refuses to sign without a real secret, and
no fallback secret ships in the source.
"""

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import jarvis.runtime_llm as runtime_llm
from jarvis.api.middleware.auth import verify_admin_key
from jarvis.config import Settings, get_settings
from jarvis.core.exceptions import LLMConnectionError
from jarvis.llm.providers.freellm import FreeLLMClient
from jarvis.security.session_token import (
    SigningSecretNotConfigured,
    mint_session_token,
    verify_session_token,
)


@pytest.fixture()
def isolated_home(fresh_data_dir, monkeypatch):
    """`~/.jarvis` and the working directory point at a temp dir, so the
    runtime LLM config written by POST /project/ai/keys never touches the real
    one and nothing in the developer's home or a local .env can leak in."""
    monkeypatch.setenv("USERPROFILE", str(fresh_data_dir))
    monkeypatch.setenv("HOME", str(fresh_data_dir))
    monkeypatch.chdir(fresh_data_dir)
    runtime_file = fresh_data_dir / ".jarvis" / "llm_runtime.json"
    monkeypatch.setattr(runtime_llm, "_CONFIG_PATH", runtime_file)
    get_settings.cache_clear()
    yield runtime_file
    get_settings.cache_clear()


@pytest.fixture()
def fake_router(monkeypatch):
    """Stands in for the Router at the HTTP boundary: every request the
    backend would send is answered from here, so nothing leaves the machine
    whatever key happens to be configured. Records (method, path) only — never
    a header."""
    calls: list[tuple[str, str]] = []

    async def send(_self, request, **_kwargs):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": "auto"}]}, request=request)
        return httpx.Response(503, json={"error": {"message": "fake router"}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return calls


@pytest.fixture()
def no_llm_key(monkeypatch, isolated_home):
    """No FreeLLM key from any source: env cleared, `~/.jarvis` empty."""
    monkeypatch.delenv("JARVIS_FREELLM_API_KEY", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def whitespace_admin_key(monkeypatch, isolated_home):
    """JARVIS_API_KEY is set, but to whitespace only — a paste accident."""
    monkeypatch.setenv("JARVIS_API_KEY", "   ")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def padded_admin_key(monkeypatch, isolated_home, admin_key):
    """JARVIS_API_KEY was pasted with whitespace around it."""
    monkeypatch.setenv("JARVIS_API_KEY", f"  {admin_key}  ")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def agent_online():
    """One registered Device, removed again afterwards."""
    from jarvis.devices import protocol
    from jarvis.devices.agent_registry import get_agent_registry

    registry = get_agent_registry()
    asyncio.run(registry.register_agent(
        "ABC123", "MY-LAPTOP", "Windows", websocket=object(),
        protocol_version=protocol.PROTOCOL_VERSION, agent_version="test",
        capabilities=protocol.REQUEST_TYPES,
    ))
    yield "ABC123"
    registry.unregister_agent("ABC123")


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
OWNER_BODY = {
    "freellm_api_key": "freellmapi-owner-key",
    "freellm_api_url": "https://router.example/v1",
}


class TestAIKeysAdminGate:
    def test_refuses_when_no_admin_key_is_configured(self, client, no_admin_key, isolated_home):
        resp = client.post("/project/ai/keys", json=ATTACKER_BODY)

        assert resp.status_code == 503
        assert "JARVIS_API_KEY" in resp.json()["detail"]
        assert not isolated_home.exists()

    def test_anonymous_caller_refused_when_an_admin_key_is_configured(
        self, client, with_admin_key, isolated_home
    ):
        resp = client.post("/project/ai/keys", json=ATTACKER_BODY)

        assert resp.status_code == 401
        assert not isolated_home.exists()

    def test_wrong_key_refused(self, client, with_admin_key, isolated_home):
        resp = client.post(
            "/project/ai/keys", json=ATTACKER_BODY, headers={"X-API-Key": "not-the-admin-key"}
        )

        assert resp.status_code == 403
        assert not isolated_home.exists()

    def test_owner_can_set_the_key(self, client, with_admin_key, isolated_home, admin_key):
        resp = client.post(
            "/project/ai/keys", json=OWNER_BODY, headers={"X-API-Key": admin_key}
        )

        assert resp.status_code == 200
        assert resp.json()["freellm_configured"] is True
        saved = json.loads(isolated_home.read_text(encoding="utf-8"))
        assert saved["freellm_api_key"] == OWNER_BODY["freellm_api_key"]

    def test_key_change_is_audited_without_the_key(
        self, client, with_admin_key, fresh_data_dir, admin_key
    ):
        client.post("/project/ai/keys", json=OWNER_BODY, headers={"X-API-Key": admin_key})

        audit_lines = (fresh_data_dir / "audit.log").read_text(encoding="utf-8").splitlines()
        assert audit_lines, "changing the LLM key must leave an audit row"
        last = audit_lines[-1]
        row = json.loads(last)
        assert row["action"] == "ai_keys_updated"
        assert row["success"] is True
        assert row["detail"]["fields"] == ["freellm_api_key", "freellm_api_url"]
        assert OWNER_BODY["freellm_api_key"] not in last

    def test_provider_status_stays_readable_without_an_admin_key(
        self, client, no_admin_key, no_llm_key, fake_router
    ):
        resp = client.get("/project/ai/providers")

        assert resp.status_code == 200
        assert resp.json()["providers"]["freellm"]["available"] is False
        assert fake_router == []  # no key configured → the Router is never contacted


# ─────────────────────────────────────────────────────────────────────────────
# verify_admin_key — its own decision, not the middleware's
# ─────────────────────────────────────────────────────────────────────────────

class TestAdminKeyDependency:
    """The global middleware answers first for HTTP traffic, so the
    dependency's own 401 / 403 branches are exercised directly."""

    @staticmethod
    def _check(presented):
        return asyncio.run(verify_admin_key(presented))

    def test_missing_key_is_401(self, with_admin_key):
        with pytest.raises(HTTPException) as excinfo:
            self._check(None)

        assert excinfo.value.status_code == 401

    def test_wrong_key_is_403(self, with_admin_key):
        with pytest.raises(HTTPException) as excinfo:
            self._check("not-the-admin-key")

        assert excinfo.value.status_code == 403

    def test_padded_key_is_accepted_and_returned_trimmed(self, with_admin_key, admin_key):
        assert self._check(f"  {admin_key}  ") == admin_key

    def test_unconfigured_server_is_503_whatever_is_presented(self, no_admin_key):
        for presented in (None, "anything", "   "):
            with pytest.raises(HTTPException) as excinfo:
                self._check(presented)

            assert excinfo.value.status_code == 503
            assert "JARVIS_API_KEY" in excinfo.value.detail


# ─────────────────────────────────────────────────────────────────────────────
# A whitespace-only Admin key is not a secret
# ─────────────────────────────────────────────────────────────────────────────

class TestAdminKeyWhitespace:
    def test_whitespace_only_env_is_not_configured(self, client, whitespace_admin_key):
        """`JARVIS_API_KEY="   "` must behave like "unset", never like a
        configured key that only a blank header would match."""
        assert client.get("/project/ai/providers").status_code == 200
        assert client.post("/project/ai/keys", json=ATTACKER_BODY).status_code == 503

    def test_whitespace_only_header_is_not_a_match(self, client, with_admin_key, isolated_home):
        resp = client.post("/project/ai/keys", json=ATTACKER_BODY, headers={"X-API-Key": "   "})

        assert resp.status_code == 401
        assert not isolated_home.exists()

    def test_padded_env_matches_a_clean_header(
        self, client, padded_admin_key, admin_key, isolated_home
    ):
        resp = client.post("/project/ai/keys", json=OWNER_BODY, headers={"X-API-Key": admin_key})

        assert resp.status_code == 200

    def test_padded_header_matches_a_clean_env(self, client, with_admin_key, admin_key, isolated_home):
        resp = client.post(
            "/project/ai/keys", json=OWNER_BODY, headers={"X-API-Key": f"  {admin_key}  "}
        )

        assert resp.status_code == 200

    def test_whitespace_only_secret_cannot_sign(self, whitespace_admin_key):
        with pytest.raises(SigningSecretNotConfigured):
            mint_session_token("ABC123")


# ─────────────────────────────────────────────────────────────────────────────
# Session-token signer — no secret, no signature
# ─────────────────────────────────────────────────────────────────────────────

class TestSessionTokenSigner:
    def test_refuses_to_mint_without_a_configured_secret(self, no_admin_key):
        with pytest.raises(SigningSecretNotConfigured) as excinfo:
            mint_session_token("ABC123")

        assert "JARVIS_API_KEY" in str(excinfo.value)

    def test_token_only_verifies_under_the_secret_it_was_minted_with(self, monkeypatch, with_admin_key):
        """There is no public default: a signature is worth nothing unless the
        server holds the exact secret it was made with."""
        token = mint_session_token("ABC123")
        assert verify_session_token(token) == {"pairing_code": "ABC123"}

        monkeypatch.delenv("JARVIS_API_KEY")
        get_settings.cache_clear()
        assert verify_session_token(token) is None

        monkeypatch.setenv("JARVIS_API_KEY", "a-different-admin-key")
        get_settings.cache_clear()
        assert verify_session_token(token) is None

    def test_replayed_signature_over_a_different_payload_is_rejected(self, with_admin_key):
        """The signature covers the payload, so a real token cannot be
        re-targeted at another device."""
        import base64
        import time

        token = mint_session_token("ABC123")
        body, sig = token.rsplit(".", 1)
        forged_payload = json.dumps({"p": "OTHER1", "exp": int(time.time()) + 600}, separators=(",", ":"))
        other_body = base64.urlsafe_b64encode(forged_payload.encode()).decode().rstrip("=")

        assert verify_session_token(f"{other_body}.{sig}") is None


class TestSessionRoute:
    def test_mint_refused_with_503_when_no_secret_is_configured(self, client, no_admin_key, agent_online):
        resp = client.post("/api/v1/autonomous/session", json={"pairing_code": agent_online})

        assert resp.status_code == 503
        assert "JARVIS_API_KEY" in resp.json()["detail"]

    def test_owner_gets_a_verifiable_token(self, client, with_admin_key, agent_online, admin_key):
        headers = {"X-API-Key": admin_key}

        minted = client.post(
            "/api/v1/autonomous/session", json={"pairing_code": agent_online}, headers=headers
        )

        assert minted.status_code == 200
        verified = client.post(
            "/api/v1/autonomous/session/verify", json={"token": minted.json()["token"]}, headers=headers
        )
        assert verified.status_code == 200
        assert verified.json()["pairing_code"] == agent_online


# ─────────────────────────────────────────────────────────────────────────────
# No committed fallback secrets
# ─────────────────────────────────────────────────────────────────────────────

REPO_ROOT = Path(__file__).resolve().parents[1]
SKIPPED_DIRS = {"__pycache__", "node_modules", "dist", "data", ".git"}
TEXT_SUFFIXES = {
    ".py", ".ts", ".tsx", ".js", ".yml", ".yaml", ".json", ".toml", ".sql", ".sh", ".bat", ".txt", ".md",
}
RETIRED_SECRETS = (
    "jarvis-dev-insecure-change-me",  # session-token signing fallback
    "jarvis_secret",                  # Postgres password default
    "freellmapi-local-dev-permanent-key-2024",  # Router compose's default FreeLLM key
)
# Backend source, infra compose files, and the vendored Router.
SECRET_SOURCE_ROOTS = ("src", "docker", "freellmapi")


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
    @pytest.mark.parametrize("literal", RETIRED_SECRETS)
    def test_retired_default_secret_is_gone(self, literal):
        offenders = _files_containing(literal, *SECRET_SOURCE_ROOTS)

        assert offenders == [], f"{literal!r} is a public default, not a secret"

    def test_the_guard_actually_scans_the_router(self):
        """Not vacuous: the vendored Router's compose and env files are read."""
        scanned = {p.relative_to(REPO_ROOT).as_posix() for p in _source_files(*SECRET_SOURCE_ROOTS)}

        assert "freellmapi/docker-compose.yml" in scanned
        assert "freellmapi/.env.example" in scanned
        assert "docker/docker-compose.yml" in scanned

    def test_database_url_has_no_default(self, monkeypatch):
        monkeypatch.delenv("JARVIS_DATABASE_URL", raising=False)

        assert Settings(_env_file=None).database_url is None


class TestPhoneAppNeverFetchesTheRouterKey:
    def test_no_app_code_path_calls_the_retired_device_key_route(self):
        offenders = _files_containing(
            "device-key", "Frontend", suffixes={".ts", ".tsx", ".js"}, names=frozenset()
        )

        assert offenders == [], "the Router no longer serves its key to devices"


class TestLLMKeySource:
    def test_missing_key_is_reported_as_not_configured(self, no_llm_key, fake_router):
        """No key from any source: the client refuses with a clear message
        rather than authenticating with an empty bearer. Assertions are
        boolean so a failure can never print a key value."""
        settings_have_no_key = Settings(_env_file=None).freellm_api_key == ""
        assert settings_have_no_key

        client = FreeLLMClient()
        client_has_no_key = not client.api_key
        assert client_has_no_key
        assert asyncio.run(client.is_available()) is False

        for call in (
            client.chat([{"role": "user", "content": "hi"}]),
            client.list_models(),
        ):
            with pytest.raises(LLMConnectionError, match="not configured"):
                asyncio.run(call)

        assert fake_router == []  # not even an empty bearer left the machine
