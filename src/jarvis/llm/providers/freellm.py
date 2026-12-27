
"""
FreeLLM Provider.

Uses FreeLLM API (OpenAI-compatible) for AI assistance.
Works in cloud deployments without local dependencies.
"""

import json
from typing import Any, AsyncIterator

import httpx

from jarvis.llm.client import LLMClient, LLMResponse, ToolCallPayload
from jarvis.core.logging import get_logger
from jarvis.core.exceptions import LLMConnectionError, LLMResponseError
from jarvis.config import get_settings

logger = get_logger("jarvis.llm.providers.freellm")

# The Router's error code for "no available model accepts this request's tools".
TOOLS_UNSUPPORTED = "tools_unsupported"


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _router_error(body: Any) -> dict | None:
    """The Router's error object — from a JSON body or an SSE frame — if there is one."""
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else None


def _router_error_message(error: dict | None, fallback: str) -> str:
    if error is None:
        return fallback
    return str(error.get("message") or fallback)


def _router_error_details(error: dict | None) -> dict[str, Any]:
    """The facts the Router attaches to an error, so callers branch on them instead of on its text."""
    if error is None:
        return {}
    details: dict[str, Any] = {}
    for key in ("type", "code"):
        if isinstance(error.get(key), str):
            details[key] = error[key]
    if isinstance(error.get("upstream_status"), int):
        details["upstream_status"] = error["upstream_status"]
    return details


class FreeLLMClient(LLMClient):
    """FreeLLM API client."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = "auto",
        timeout: int = 120,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        """
        Initialize FreeLLM client.

        Args:
            api_key: FreeLLM API key (or use JARVIS_FREELLM_API_KEY env var)
            base_url: FreeLLM API URL (or use JARVIS_FREELLM_API_URL env var)
            model: Model to use (defaults to 'auto')
            timeout: Request timeout in seconds
            transport: Optional httpx transport (lets tests stand in for the Router)
        """
        settings = get_settings()
        self.api_key = api_key or getattr(settings, "freellm_api_key", "")
        self.base_url = base_url or getattr(settings, "freellm_api_url", "http://localhost:3001/v1")
        if self.base_url.endswith("/"):
            self.base_url = self.base_url[:-1]
        self.api_url = f"{self.base_url}/chat/completions"
        self.models_url = f"{self.base_url}/models"
        self.model = model
        self.timeout = timeout
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def is_available(self) -> bool:
        """Check if FreeLLM API is available."""
        if not self.api_key:
            logger.warning("FreeLLM API key not configured")
            return False

        try:
            # Simple models list request to verify API key
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(
                    self.models_url,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
                return response.status_code == 200
        except Exception as e:
            logger.warning(f"FreeLLM availability check failed: {e}")
            return False

    async def chat(
        self,
        messages: list[dict[str, str]],
        system: str | None = None,
        **kwargs,
    ) -> str:
        """
        Send a chat message to FreeLLM.
        """
        data = await self._chat_raw(messages, system, **kwargs)
        return data["choices"][0]["message"]["content"]

    async def chat_with_tools(
        self,
        messages: list[dict[str, str]],
        system: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        **kwargs,
    ) -> LLMResponse:
        """Chat with native function calling; degrades to text only when tools are unsupported.

        FreeLLM rotates across many free-tier models and not all of them
        accept a `tools` parameter. When the Router reports that no available
        model supports tool calling, we retry once without them — the
        caller's typed text parser takes over, so the agent loop keeps working
        on any model. Every other failure (rate limit, outage, timeout, a
        rejected parameter) is raised as-is: a second full request would only
        hit the same wall.
        """
        model = kwargs.get("model", self.model)
        try:
            data = await self._chat_raw(messages, system, tools=tools, **kwargs)
        except LLMResponseError as e:
            if not tools or e.details.get("code") != TOOLS_UNSUPPORTED:
                raise
            logger.warning("No model supports tool calling (%s); retrying in text mode", e)
            data = await self._chat_raw(messages, system, **kwargs)

        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        tool_calls = [
            ToolCallPayload(
                id=tc.get("id", ""),
                name=(tc.get("function") or {}).get("name", ""),
                arguments=(tc.get("function") or {}).get("arguments", "{}"),
            )
            for tc in (message.get("tool_calls") or [])
            if isinstance(tc, dict)
        ]
        return LLMResponse(
            content=message.get("content") or "",
            model=data.get("model", model),
            tool_calls=tool_calls,
            usage=data.get("usage"),
            finish_reason=choice.get("finish_reason"),
        )

    @staticmethod
    def _api_messages(messages: list[dict], system: str | None) -> list[dict]:
        """
        Convert internal messages to API format.

        Tool-loop messages (assistant turns carrying `tool_calls`, and
        `tool`-role observations with their tool_call_id) MUST be forwarded
        verbatim — flattening them to role/content made multi-turn tool loops
        invisible to the model, so it re-asked instead of acting on results.
        """
        api_messages: list[dict] = []
        if system:
            api_messages.append({"role": "system", "content": system})
        for msg in messages:
            if msg.get("tool_calls") or msg.get("role") == "tool":
                forwarded = {
                    k: v for k, v in msg.items()
                    if k in ("role", "content", "tool_calls", "tool_call_id", "name")
                }
                api_messages.append(forwarded)
            else:
                api_messages.append({
                    "role": msg.get("role", "user"),
                    "content": msg.get("content", ""),
                })
        return api_messages

    def _require_api_key(self) -> None:
        """Every call that would authenticate refuses the same way when no key
        is configured — never an empty bearer token and a silent fallback."""
        if not self.api_key:
            raise LLMConnectionError(
                "FreeLLM API key not configured. Set JARVIS_FREELLM_API_KEY environment variable."
            )

    async def _chat_raw(
        self,
        messages: list[dict[str, str]],
        system: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        **kwargs,
    ) -> dict:
        """POST one chat completion and return the raw response JSON."""
        self._require_api_key()

        api_messages = self._api_messages(messages, system)

        model = kwargs.get("model", self.model)
        payload: dict[str, Any] = {
            "model": model,
            "messages": api_messages,
            "temperature": kwargs.get("temperature", 0.7),
            "max_tokens": kwargs.get("max_tokens", 4096),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = kwargs.get("tool_choice", "auto")

        try:
            response = await self._client.post(
                self.api_url,
                headers=self._auth_headers(),
                json=payload,
            )

            if response.status_code != 200:
                error = _router_error(_json_or_none(response))
                raise LLMResponseError(
                    f"FreeLLM API error: {_router_error_message(error, f'HTTP {response.status_code}')}",
                    details=_router_error_details(error),
                )

            return response.json()

        except httpx.TimeoutException:
            raise LLMResponseError(f"FreeLLM request timed out after {self.timeout}s")
        except httpx.RequestError as e:
            raise LLMConnectionError(f"Failed to connect to FreeLLM: {e}")

    async def generate(
        self,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        **kwargs,
    ) -> str:
        """Generate a response using FreeLLM."""
        messages = [{"role": "user", "content": prompt}]
        return await self.chat(
            messages=messages,
            system=system,
            model=model or self.model,
            **kwargs,
        )

    async def chat_stream(
        self,
        messages: list[dict[str, str]],
        system: str | None = None,
        **kwargs,
    ) -> AsyncIterator[str]:
        """Stream a chat response from FreeLLM.

        Raises `LLMResponseError` when the Router ends the stream with a
        `stream_error` frame (a Partial-stream failure): what was streamed
        before it has already been yielded, and the answer must not end as
        if it were complete.
        """
        self._require_api_key()

        api_messages = self._api_messages(messages, system)

        model = kwargs.get("model", self.model)

        try:
            async with self._client.stream(
                "POST",
                self.api_url,
                headers=self._auth_headers(),
                json={
                    "model": model,
                    "messages": api_messages,
                    "temperature": kwargs.get("temperature", 0.7),
                    "max_tokens": kwargs.get("max_tokens", 4096),
                    "stream": True,
                },
            ) as response:
                # A failed stream (401/402/429/5xx) yields no `data:` lines —
                # without this check the caller saw an empty completion that
                # looked like success.
                if response.status_code != 200:
                    await response.aread()
                    error = _router_error(_json_or_none(response))
                    raise LLMResponseError(
                        f"FreeLLM stream error: HTTP {response.status_code}: "
                        f"{_router_error_message(error, response.text[:500])}",
                        details=_router_error_details(error),
                    )
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    error = _router_error(chunk)
                    if error is not None:
                        # The Router's terminal frame for a stream that broke
                        # after the first token. It is never followed by
                        # [DONE]; swallowing it truncated the answer silently.
                        raise LLMResponseError(
                            f"FreeLLM stream error: {_router_error_message(error, 'stream interrupted')}",
                            details=_router_error_details(error),
                        )
                    if not isinstance(chunk, dict):
                        continue
                    choices = chunk.get("choices") or []
                    delta = (choices[0].get("delta") if choices and isinstance(choices[0], dict) else {}) or {}
                    content = delta.get("content", "")
                    if content:
                        yield content

        except httpx.TimeoutException:
            raise LLMResponseError(f"FreeLLM stream timed out after {self.timeout}s")
        except httpx.RequestError as e:
            raise LLMConnectionError(f"Failed to connect to FreeLLM: {e}")

    async def model_catalog(self) -> list[dict[str, Any]]:
        """The Router's Model catalog: every enabled model with its verification state.

        `verified` means the Router probed the model recently and it answered
        (see CONTEXT.md). A Router that predates verification sends no such
        field, which reads as unverified rather than failing the catalog.
        """
        self._require_api_key()
        try:
            response = await self._client.get(self.models_url, headers=self._auth_headers())
            if response.status_code != 200:
                error = _router_error(_json_or_none(response))
                raise LLMResponseError(
                    f"FreeLLM models error: {_router_error_message(error, f'HTTP {response.status_code}')}",
                    details=_router_error_details(error),
                )
            data = response.json().get("data", [])
        except httpx.TimeoutException:
            raise LLMResponseError(f"FreeLLM models request timed out after {self.timeout}s")
        except httpx.RequestError as e:
            raise LLMConnectionError(f"Failed to connect to FreeLLM: {e}")

        return [
            {
                "id": entry.get("id"),
                "name": entry.get("name") or entry.get("id"),
                "platform": entry.get("owned_by"),
                "verified": bool(entry.get("verified")),
                "verified_at": entry.get("verified_at"),
            }
            for entry in data
            if isinstance(entry, dict) and entry.get("id")
        ]

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    async def list_models(self) -> list[str]:
        """List available FreeLLM models."""
        # Outside the try below: "not configured" is a real answer, not a
        # transient failure to hide behind the ["auto"] fallback.
        self._require_api_key()
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(
                    self.models_url,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
                if response.status_code == 200:
                    data = response.json()
                    return [m["id"] for m in data.get("data", [])]
        except Exception:
            pass
        return ["auto"]

    async def close(self):
        """Close the HTTP client."""
        await self._client.aclose()

__all__ = ["FreeLLMClient"]
