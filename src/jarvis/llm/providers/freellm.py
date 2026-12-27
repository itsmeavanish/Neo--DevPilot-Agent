
"""
FreeLLM Provider.

Uses FreeLLM API (OpenAI-compatible) for AI assistance.
Works in cloud deployments without local dependencies.
"""

import os
from typing import Any, AsyncIterator

import httpx

from jarvis.llm.client import LLMClient, LLMResponse, ToolCallPayload
from jarvis.core.logging import get_logger
from jarvis.core.exceptions import LLMConnectionError, LLMResponseError
from jarvis.config import get_settings

logger = get_logger("jarvis.llm.providers.freellm")


class FreeLLMClient(LLMClient):
    """FreeLLM API client."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = "auto",
        timeout: int = 120,
    ):
        """
        Initialize FreeLLM client.

        Args:
            api_key: FreeLLM API key (or use JARVIS_FREELLM_API_KEY env var)
            base_url: FreeLLM API URL (or use JARVIS_FREELLM_API_URL env var)
            model: Model to use (defaults to 'auto')
            timeout: Request timeout in seconds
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
        self._client = httpx.AsyncClient(timeout=timeout)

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
        """Chat with native function calling; degrades to text on rejection.

        FreeLLM rotates across many free-tier models and not all of them
        accept a `tools` parameter. If the request fails with tools, we
        retry once without them — the caller's typed text parser takes
        over, so the agent loop keeps working on any model.
        """
        model = kwargs.get("model", self.model)
        try:
            data = await self._chat_raw(messages, system, tools=tools, **kwargs)
        except LLMResponseError as e:
            if not tools:
                raise
            logger.warning("Tools request rejected (%s); retrying in text mode", e)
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
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )

            if response.status_code != 200:
                error_data = {}
                try:
                    error_data = response.json()
                except Exception:
                    pass
                raise LLMResponseError(
                    f"FreeLLM API error: {error_data.get('error', {}).get('message', f'HTTP {response.status_code}')}"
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
        """Stream a chat response from FreeLLM."""
        self._require_api_key()

        api_messages = self._api_messages(messages, system)

        model = kwargs.get("model", self.model)

        try:
            async with self._client.stream(
                "POST",
                self.api_url,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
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
                    body = (await response.aread()).decode("utf-8", errors="replace")[:500]
                    raise LLMResponseError(
                        f"FreeLLM stream error: HTTP {response.status_code}: {body}"
                    )
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        data = line[6:]
                        if data == "[DONE]":
                            break
                        try:
                            import json
                            chunk = json.loads(data)
                            content = chunk["choices"][0]["delta"].get("content", "")
                            if content:
                                yield content
                        except (json.JSONDecodeError, KeyError):
                            continue

        except httpx.TimeoutException:
            raise LLMResponseError(f"FreeLLM stream timed out after {self.timeout}s")
        except httpx.RequestError as e:
            raise LLMConnectionError(f"Failed to connect to FreeLLM: {e}")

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
