"""
The phone's view of the Router's Model catalog.

`enabled` is what the Router lists; `verified` is the subset that answered a
recent probe (CONTEXT.md, "Model catalog"). The phone shows the two groups
separately, verified first.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, AsyncIterator, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from jarvis.core.exceptions import LLMConnectionError, LLMResponseError

if TYPE_CHECKING:
    from jarvis.llm.providers.freellm import FreeLLMClient

router = APIRouter()


class AIModelInfo(BaseModel):
    id: str
    name: str
    platform: Optional[str] = None
    verified: bool = False
    verified_at: Optional[str] = None


class AIModelsResponse(BaseModel):
    enabled: list[AIModelInfo]
    verified: list[AIModelInfo]


async def get_freellm_client() -> AsyncIterator[FreeLLMClient]:
    """A FreeLLM client from the shared factory, built from settings, closed when the request ends."""
    from jarvis.config import get_settings
    from jarvis.llm.client import create_llm_client

    settings = get_settings()
    client = create_llm_client(
        api_key=settings.freellm_api_key,
        base_url=getattr(settings, "freellm_api_url", "http://localhost:3001/v1"),
    )
    try:
        yield client
    finally:
        await client.close()


@router.get("/project/ai/models", response_model=AIModelsResponse)
async def get_ai_models(client: FreeLLMClient = Depends(get_freellm_client)) -> AIModelsResponse:
    """Every model the Router has enabled, and the verified ones among them."""
    if not client.api_key:
        raise HTTPException(status_code=503, detail="FreeLLM API key not configured. Set it in Settings.")
    try:
        models = await client.model_catalog()
    except LLMConnectionError as e:
        raise HTTPException(status_code=503, detail=f"Cannot reach the AI router: {e.message}")
    except LLMResponseError as e:
        raise HTTPException(status_code=502, detail=e.message)

    enabled = [AIModelInfo(**model) for model in models]
    return AIModelsResponse(enabled=enabled, verified=[model for model in enabled if model.verified])
