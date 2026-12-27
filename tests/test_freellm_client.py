"""
FreeLLM client at its boundary with the Router: how it behaves when the
Router fails a request or a stream. The Router is the external system, so it
is the only thing faked here (an httpx transport that speaks its wire format).
"""

import json

import httpx
import pytest

from jarvis.core.exceptions import LLMConnectionError, LLMResponseError
from jarvis.llm.providers.freellm import FreeLLMClient

ROUTER = "http://router.test/v1"
HI = [{"role": "user", "content": "hi"}]
TOOLS = [{
    "type": "function",
    "function": {"name": "list_directory", "parameters": {"type": "object"}},
}]


def _frame(payload) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _token(text: str) -> str:
    return _frame({"id": "c1", "object": "chat.completion.chunk", "model": "m",
                   "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})


# The Router's terminal frame for a Partial-stream failure.
STREAM_ERROR = _frame({
    "error": {
        "message": "Provider error (GPT-OSS 120B): stream interrupted",
        "type": "stream_error",
    },
})
DONE = "data: [DONE]\n\n"


def _json(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body)


def _answer(text: str) -> httpx.Response:
    return _json(200, {"id": "chatcmpl-1", "model": "m", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"},
    ], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


def _client(handler) -> FreeLLMClient:
    return FreeLLMClient(api_key="test-key", base_url=ROUTER, transport=httpx.MockTransport(handler))


def _recording(respond):
    """A Router that answers each request with `respond(body)` and remembers every request."""
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        return respond(body, request)

    return handler, requests


class TestChatStreamPartialFailure:
    async def test_raises_on_the_router_stream_error_frame(self):
        client = _client(lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=_token("Hel") + STREAM_ERROR + DONE,
        ))
        received = []

        with pytest.raises(LLMResponseError, match="stream interrupted"):
            async for piece in client.chat_stream(HI):
                received.append(piece)

        # What did arrive is delivered first; the failure is then surfaced
        # instead of ending the answer as if it were complete.
        assert received == ["Hel"]

    async def test_raises_when_the_error_frame_ends_the_stream(self):
        # The Router sends no [DONE] after its stream_error.
        client = _client(lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=_token("Hel") + STREAM_ERROR,
        ))

        with pytest.raises(LLMResponseError, match="stream interrupted"):
            async for _piece in client.chat_stream(HI):
                pass

    async def test_error_details_carry_the_upstream_status(self):
        frame = _frame({"error": {
            "message": "Provider error (X): stream interrupted",
            "type": "stream_error", "upstream_status": 502,
        }})
        client = _client(lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=frame,
        ))

        with pytest.raises(LLMResponseError) as raised:
            async for _piece in client.chat_stream(HI):
                pass

        assert raised.value.details == {"type": "stream_error", "upstream_status": 502}

    async def test_a_complete_stream_still_ends_normally(self):
        client = _client(lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=_token("Hel") + _token("lo") + DONE,
        ))

        pieces = [piece async for piece in client.chat_stream(HI)]

        assert pieces == ["Hel", "lo"]

    async def test_a_non_200_stream_is_an_error(self):
        client = _client(lambda request: _json(502, {"error": {"message": "Provider error (X): down"}}))

        with pytest.raises(LLMResponseError, match="502"):
            async for _piece in client.chat_stream(HI):
                pass


class TestChatWithToolsDegrade:
    async def test_retries_without_tools_when_the_router_reports_tools_unsupported(self):
        def respond(body: dict, _request: httpx.Request) -> httpx.Response:
            if "tools" in body:
                return _json(400, {"error": {
                    "message": "No enabled model supports tool calling (tried 9). Last error: ...",
                    "type": "invalid_request_error",
                    "code": "tools_unsupported",
                    "upstream_status": 400,
                }})
            return _answer("listed 3 files")

        handler, requests = _recording(respond)

        response = await _client(handler).chat_with_tools(HI, tools=TOOLS)

        assert response.content == "listed 3 files"
        assert response.tool_calls == []
        assert [body.get("tools") is not None for body in requests] == [True, False]

    @pytest.mark.parametrize(
        "status, error",
        [
            (429, {"message": "All models rate-limited. Last error: Groq API error 429: Rate limit reached",
                   "type": "rate_limit_error"}),
            (502, {"message": "Provider error (X): Groq API error 503: Service Unavailable",
                   "type": "provider_error", "upstream_status": 503}),
            # A 400 the Router did NOT classify as a tools rejection.
            (502, {"message": "Provider error (X): Groq API error 400: max_tokens must be <= 8192",
                   "type": "provider_error", "upstream_status": 400}),
        ],
    )
    async def test_a_rate_limit_or_outage_is_raised_without_a_second_request(self, status, error):
        handler, requests = _recording(lambda body, _request: _json(status, {"error": error}))

        with pytest.raises(LLMResponseError):
            await _client(handler).chat_with_tools(HI, tools=TOOLS)

        # A second full request would only hit the same wall.
        assert len(requests) == 1

    async def test_a_timeout_is_raised_without_a_second_request(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            raise httpx.ReadTimeout("slow", request=request)

        with pytest.raises(LLMResponseError, match="timed out"):
            await _client(handler).chat_with_tools(HI, tools=TOOLS)

        assert len(seen) == 1

    async def test_the_error_carries_the_router_type_and_upstream_status(self):
        handler, _requests = _recording(lambda body, _request: _json(502, {"error": {
            "message": "Provider error (X): Groq API error 400: invalid temperature",
            "type": "provider_error", "upstream_status": 400,
        }}))

        with pytest.raises(LLMResponseError) as raised:
            await _client(handler).chat_with_tools(HI, tools=TOOLS)

        assert raised.value.details == {"type": "provider_error", "upstream_status": 400}


class TestModelCatalog:
    async def test_reads_the_router_catalog_and_normalizes_entries(self):
        catalog = {"object": "list", "data": [
            {"id": "auto", "object": "model", "owned_by": "freellmapi", "name": "Auto"},
            {"id": "groq/llama", "object": "model", "owned_by": "groq", "name": "Llama",
             "verified": True, "verified_at": "2026-12-27T12:00:00.000Z"},
            {"id": "groq/other", "object": "model", "owned_by": "groq", "name": "Other",
             "verified": False, "verified_at": None},
        ]}
        client = _client(lambda request: _json(200, catalog))

        models = await client.model_catalog()

        assert models == [
            {"id": "auto", "name": "Auto", "platform": "freellmapi", "verified": False, "verified_at": None},
            {"id": "groq/llama", "name": "Llama", "platform": "groq", "verified": True,
             "verified_at": "2026-12-27T12:00:00.000Z"},
            {"id": "groq/other", "name": "Other", "platform": "groq", "verified": False, "verified_at": None},
        ]

    async def test_a_router_without_verification_fields_still_lists_models(self):
        # A Router that predates `verified` must not break the catalog.
        catalog = {"object": "list", "data": [{"id": "m1", "object": "model", "owned_by": "groq"}]}
        client = _client(lambda request: _json(200, catalog))

        assert await client.model_catalog() == [
            {"id": "m1", "name": "m1", "platform": "groq", "verified": False, "verified_at": None},
        ]

    async def test_an_unreachable_router_is_a_connection_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with pytest.raises(LLMConnectionError):
            await _client(handler).model_catalog()

    async def test_an_unauthorized_router_is_a_response_error(self):
        client = _client(lambda request: _json(401, {"error": {"message": "Invalid API key"}}))

        with pytest.raises(LLMResponseError, match="Invalid API key"):
            await client.model_catalog()
