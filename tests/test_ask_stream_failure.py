"""
The ask-stream endpoint must never pass a failed stream off as an answer.
The Router's terminal `stream_error` frame becomes an SSE `error` event and
then `[DONE]` — never an assistant message, never a `done` event. Only text a
model really produced before the failure is kept. The Router is the only thing
faked (an httpx transport), so the whole path is real: client -> service ->
endpoint -> session history.
"""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from jarvis.config import get_settings

ROUTER = "http://router.test/v1"
STREAM_ERROR_TEXT = "Provider error (Groq/llama-3.3-70b-versatile): stream interrupted"


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


TOKEN = _sse({"id": "c1", "object": "chat.completion.chunk", "model": "m", "created": 1,
              "choices": [{"index": 0, "delta": {"content": "The answer is "}, "finish_reason": None}]})
STREAM_ERROR = _sse({"error": {"message": STREAM_ERROR_TEXT, "type": "stream_error"}})
DONE = "data: [DONE]\n\n"


def _router(frames: list[str]) -> httpx.MockTransport:
    """A Router that answers its catalog, then streams exactly `frames` for a chat."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": "auto", "object": "model"}]})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(frames))

    return httpx.MockTransport(handler)


def _unreachable(error: Exception) -> httpx.MockTransport:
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


def _router_reachable_by(app, transport: httpx.MockTransport, monkeypatch):
    from jarvis.llm import ai_service
    from jarvis.llm.providers.freellm import FreeLLMClient

    async def client(*, preferred_provider="freellm", model=None):
        return FreeLLMClient(api_key="test-key", base_url=ROUTER, transport=transport)

    monkeypatch.setattr(ai_service, "get_streaming_llm_client", client)


def _ask(app) -> tuple[list, str]:
    """One ask-stream turn: (events in order, the raw SSE body)."""
    with TestClient(app).stream("POST", "/project/ai/ask-stream", json={"prompt": "hi"}) as response:
        assert response.status_code == 200
        raw = "".join(response.iter_text())
    events = [json.loads(line[6:]) if line != "data: [DONE]" else "[DONE]"
              for line in raw.split("\n\n") if line.startswith("data: ")]
    return events, raw


def _history(app, session_id: str) -> list[dict]:
    response = TestClient(app).get(f"/project/ai/sessions/{session_id}")
    assert response.status_code == 200
    return response.json()["messages"]


def _shape(events: list) -> list[str]:
    return [e["type"] if isinstance(e, dict) else e for e in events]


class TestAFailedStreamIsNotAnAnswer:
    def test_a_mid_stream_error_ends_in_an_error_event_and_done_never_a_done_event(self, app, monkeypatch):
        _router_reachable_by(app, _router([TOKEN, STREAM_ERROR]), monkeypatch)

        events, raw = _ask(app)

        assert _shape(events) == ["session", "token", "error", "[DONE]"]
        assert STREAM_ERROR_TEXT in events[2]["content"]
        assert '"type": "done"' not in raw
        assert '"type": "token"' in raw  # the token that did arrive was streamed

    def test_only_the_text_the_model_produced_is_saved_never_the_error(self, app, monkeypatch):
        _router_reachable_by(app, _router([TOKEN, STREAM_ERROR]), monkeypatch)

        events, _ = _ask(app)
        session_id = events[0]["session_id"]

        messages = _history(app, session_id)
        assert [(m["role"], m["content"]) for m in messages] == [
            ("user", "hi"),
            ("assistant", "The answer is "),  # a genuine (truncated) answer
        ]
        assert all(STREAM_ERROR_TEXT not in m["content"] for m in messages)

    def test_an_error_before_the_first_token_saves_no_assistant_message_at_all(self, app, monkeypatch):
        _router_reachable_by(app, _router([STREAM_ERROR]), monkeypatch)

        events, raw = _ask(app)
        session_id = events[0]["session_id"]

        assert _shape(events) == ["session", "error", "[DONE]"]
        assert '"type": "done"' not in raw
        assert _history(app, session_id) == []

    def test_no_api_key_is_an_error_event_not_a_chatty_answer(self, app, monkeypatch):
        monkeypatch.setenv("JARVIS_FREELLM_API_KEY", "")
        get_settings.cache_clear()

        events, raw = _ask(app)

        assert _shape(events) == ["session", "error", "[DONE]"]
        assert "not configured" in events[1]["content"]
        assert '"type": "done"' not in raw
        assert _history(app, events[0]["session_id"]) == []

    def test_an_unreachable_router_is_an_error_event_naming_the_reason(self, app, monkeypatch):
        _router_reachable_by(app, _unreachable(httpx.ConnectError("refused")), monkeypatch)

        events, raw = _ask(app)

        assert _shape(events) == ["session", "error", "[DONE]"]
        assert "refused" in events[1]["content"]
        assert '"type": "done"' not in raw


class TestACleanStreamIsUnchanged:
    def test_it_still_saves_the_answer_and_ends_in_done(self, app, monkeypatch):
        _router_reachable_by(app, _router([TOKEN, DONE]), monkeypatch)

        events, raw = _ask(app)

        assert _shape(events) == ["session", "token", "done", "[DONE]"]
        assert events[2]["content"] == "The answer is "
        assert [(m["role"], m["content"]) for m in _history(app, events[0]["session_id"])] == [
            ("user", "hi"),
            ("assistant", "The answer is "),
        ]
