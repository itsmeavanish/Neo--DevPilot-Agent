"""
The phone's view of the Router's Model catalog (GET /project/ai/models) and
the model a request pins for the agent. The Router is the only thing faked.
"""

import httpx
import pytest
from fastapi.testclient import TestClient

from jarvis.config import get_settings

ROUTER = "http://router.test/v1"


def _router_catalog(status: int = 200) -> httpx.MockTransport:
    catalog = {"object": "list", "data": [
        {"id": "auto", "object": "model", "owned_by": "freellmapi", "name": "Auto (router picks)"},
        {"id": "groq/llama", "object": "model", "owned_by": "groq", "name": "Llama",
         "verified": True, "verified_at": "2026-12-27T12:00:00.000Z"},
        {"id": "groq/other", "object": "model", "owned_by": "groq", "name": "Other",
         "verified": False, "verified_at": None},
        {"id": "groq/older", "object": "model", "owned_by": "groq", "name": "Older",
         "verified": True, "verified_at": "2026-12-20T12:00:00.000Z"},
    ]}
    return httpx.MockTransport(lambda request: httpx.Response(status, json=catalog))


def _failing_router(error: Exception) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error
    return httpx.MockTransport(handler)


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The real app, with FreeLLM pointed at a test URL and state under tmp_path."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JARVIS_FREELLM_API_URL", ROUTER)
    monkeypatch.setenv("JARVIS_FREELLM_API_KEY", "test-key")
    monkeypatch.setenv("JARVIS_FREELLM_MODEL", "auto")
    get_settings.cache_clear()
    from jarvis.main import app as fastapi_app
    yield fastapi_app
    fastapi_app.dependency_overrides.clear()
    get_settings.cache_clear()


def _router_reachable(app, transport: httpx.MockTransport):
    from jarvis.api.v1.mobile import ai_models
    from jarvis.llm.providers.freellm import FreeLLMClient

    def client():
        return FreeLLMClient(api_key="test-key", base_url=ROUTER, transport=transport)

    app.dependency_overrides[ai_models.get_freellm_client] = client


class TestModelCatalogEndpoint:
    def test_lists_enabled_models_and_the_verified_subset(self, app):
        _router_reachable(app, _router_catalog())

        response = TestClient(app).get("/project/ai/models")

        assert response.status_code == 200
        body = response.json()
        assert [m["id"] for m in body["enabled"]] == ["auto", "groq/llama", "groq/other", "groq/older"]
        # Verified is a subset of enabled, carrying when each was verified.
        assert body["verified"] == [
            {"id": "groq/llama", "name": "Llama", "platform": "groq",
             "verified": True, "verified_at": "2026-12-27T12:00:00.000Z"},
            {"id": "groq/older", "name": "Older", "platform": "groq",
             "verified": True, "verified_at": "2026-12-20T12:00:00.000Z"},
        ]
        assert body["enabled"][1] == body["verified"][0]

    def test_no_key_configured_is_a_503_not_an_empty_catalog(self, app, monkeypatch):
        monkeypatch.setenv("JARVIS_FREELLM_API_KEY", "")
        get_settings.cache_clear()

        response = TestClient(app).get("/project/ai/models")

        assert response.status_code == 503
        assert "not configured" in response.json()["detail"]

    def test_an_unreachable_router_is_a_503_with_a_reason(self, app):
        _router_reachable(app, _failing_router(httpx.ConnectError("refused")))

        response = TestClient(app).get("/project/ai/models")

        assert response.status_code == 503
        assert "Cannot reach" in response.json()["detail"]

    def test_a_router_that_refuses_the_key_is_a_502(self, app):
        refused = httpx.MockTransport(lambda request: httpx.Response(
            401, json={"error": {"message": "Invalid API key"}}))
        _router_reachable(app, refused)

        response = TestClient(app).get("/project/ai/models")

        assert response.status_code == 502
        assert "Invalid API key" in response.json()["detail"]

    def test_the_client_comes_from_the_shared_factory_built_from_settings(self, app, monkeypatch):
        from jarvis.llm import client as llm_client
        from jarvis.llm.providers.freellm import FreeLLMClient

        built = []

        def factory(**kwargs):
            built.append(kwargs)
            return FreeLLMClient(transport=_router_catalog(), **kwargs)

        monkeypatch.setattr(llm_client, "create_llm_client", factory)

        response = TestClient(app).get("/project/ai/models")

        assert response.status_code == 200
        assert built == [{"api_key": "test-key", "base_url": ROUTER}]


class TestAgentStreamPinnedModel:
    def test_the_requested_model_is_what_the_agent_runs_on(self, app, monkeypatch):
        from jarvis.llm import ai_service

        asked = []

        async def no_client(*, preferred_provider="auto", model=None):
            asked.append(model)
            return None

        monkeypatch.setattr(ai_service, "get_streaming_llm_client", no_client)
        client = TestClient(app)

        with client.stream("POST", "/project/ai/agent-stream", json={
            "message": "list the files", "model": "groq/llama",
        }) as response:
            events = "".join(response.iter_text())

        assert response.status_code == 200
        assert asked == ["groq/llama"]
        assert '"type": "error"' in events  # no client → reported, not raised

    def test_without_a_model_the_router_still_decides(self, app, monkeypatch):
        from jarvis.llm import ai_service

        asked = []

        async def no_client(*, preferred_provider="auto", model=None):
            asked.append(model)
            return None

        monkeypatch.setattr(ai_service, "get_streaming_llm_client", no_client)

        with TestClient(app).stream("POST", "/project/ai/agent-stream", json={"message": "list the files"}) as r:
            r.read()

        assert asked == ["auto"]
