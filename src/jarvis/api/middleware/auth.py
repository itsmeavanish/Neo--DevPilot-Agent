"""
API Key Authentication Middleware.

Validates API key for protected endpoints.

Behavior:
  - If an API key IS configured: every non-public request must carry a
    matching `X-API-Key` header (compared in constant time).
  - If no key is configured: requests pass, but a loud one-time warning
    is logged — set `JARVIS_REQUIRE_API_KEY=true` to fail closed instead
    (503 with setup instructions) so an unconfigured deploy can never
    silently run open.
  - CORS preflights (OPTIONS) always pass: they carry no credentials.
"""

import secrets

from fastapi import Request, HTTPException, Security
from fastapi.security import APIKeyHeader
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from jarvis.config import get_settings
from jarvis.core.logging import get_logger

logger = get_logger("jarvis.api.auth")

# API key header
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

# Public endpoints that don't require authentication
PUBLIC_ENDPOINTS = {
    "/",
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/api/v1/system/health",
}

_warned_open_auth = False


def _matches_configured(api_key: str | None, configured: str) -> bool:
    """Constant-time comparison — never `==` on secrets."""
    if not api_key:
        return False
    return secrets.compare_digest(api_key, configured)


async def verify_api_key(api_key: str = Security(api_key_header)) -> str:
    """
    Dependency to verify API key.

    Usage:
        @router.get("/protected")
        async def protected_route(api_key: str = Depends(verify_api_key)):
            ...
    """
    settings = get_settings()

    if not settings.api_key:
        if settings.require_api_key:
            raise HTTPException(
                status_code=503,
                detail="Server is locked (JARVIS_REQUIRE_API_KEY=true) but no API key is configured.",
            )
        return "no-auth"

    if not _matches_configured(api_key, settings.api_key):
        if api_key:
            logger.warning("Invalid API key attempt")
            raise HTTPException(status_code=403, detail="Invalid API key")
        raise HTTPException(
            status_code=401,
            detail="Missing API key. Provide X-API-Key header.",
        )

    return api_key


async def verify_admin_api_key(api_key: str = Security(api_key_header)) -> str:
    """
    Dependency for owner-only mutations (e.g. changing the server-wide LLM key).

    Unlike `verify_api_key` this never degrades to open access: when no API key
    is configured there is no way to tell the owner from anyone else, so the
    route fails closed (503) instead of running open in dev mode.

    Usage:
        @router.post("/owner-only", dependencies=[Depends(verify_admin_api_key)])
        async def owner_only_route(): ...
    """
    settings = get_settings()

    if not settings.api_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "Admin access is not configured: set JARVIS_API_KEY on the server "
                "and send it as the X-API-Key header to change this setting."
            ),
        )

    return await verify_api_key(api_key)


class APIKeyMiddleware(BaseHTTPMiddleware):
    """
    Middleware to validate API key on all requests.

    Checks X-API-Key header against configured key.
    Public endpoints and CORS preflights are exempted.

    Note: BaseHTTPMiddleware does NOT intercept WebSocket connections —
    the WS endpoints (agent + phone) call `verify_websocket_credentials`
    themselves at the top of their handlers.
    """

    async def dispatch(self, request: Request, call_next):
        global _warned_open_auth
        settings = get_settings()

        # CORS preflight carries no credentials — always pass.
        if request.method == "OPTIONS":
            return await call_next(request)

        if not settings.api_key:
            if settings.require_api_key:
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": (
                            "Authentication required: set JARVIS_API_KEY on the server "
                            "and add the same key in the app's settings."
                        ),
                        "code": "AUTH_REQUIRED_NOT_CONFIGURED",
                    },
                )
            if not _warned_open_auth:
                _warned_open_auth = True
                logger.warning(
                    "AUTH: no API key configured — all endpoints are OPEN. "
                    "Set JARVIS_API_KEY (and JARVIS_REQUIRE_API_KEY=true to fail closed)."
                )
            return await call_next(request)

        # Check if endpoint is public
        path = request.url.path
        if path in PUBLIC_ENDPOINTS or path.startswith("/docs") or path.startswith("/redoc"):
            return await call_next(request)

        api_key = request.headers.get("X-API-Key")

        if not api_key:
            return JSONResponse(
                status_code=401,
                content={
                    "detail": "Missing API key. Provide X-API-Key header.",
                    "code": "MISSING_API_KEY",
                },
            )

        if not _matches_configured(api_key, settings.api_key):
            logger.warning(f"Invalid API key from {request.client.host if request.client else 'unknown'}")
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Invalid API key",
                    "code": "INVALID_API_KEY",
                },
            )

        # Valid key, continue
        return await call_next(request)


def websocket_rejection_reason(websocket) -> str | None:
    """
    Validate API-key credentials on a WebSocket handshake.

    Browser/React-Native WebSocket clients cannot set custom headers, so the
    key may arrive as the `X-API-Key` header (Python `websockets` clients),
    or as an `api_key` / `token` query parameter (browser clients).

    Returns None when the connection may proceed; otherwise a short machine
    reason ("missing-api-key" | "invalid-api-key" | "server-locked") that the
    caller should deliver via close(code=1008, reason=...).
    """
    settings = get_settings()

    if not settings.api_key:
        global _warned_open_auth
        if settings.require_api_key:
            return "server-locked"
        if not _warned_open_auth:
            _warned_open_auth = True
            logger.warning(
                "AUTH: no API key configured — WebSocket endpoints are OPEN. "
                "Set JARVIS_API_KEY (and JARVIS_REQUIRE_API_KEY=true to fail closed)."
            )
        return None

    key = (
        websocket.headers.get("X-API-Key")
        or websocket.query_params.get("api_key")
        or websocket.query_params.get("token")
    )
    if not key:
        return "missing-api-key"
    if not _matches_configured(key, settings.api_key):
        logger.warning(
            "Invalid API key on WebSocket from %s",
            websocket.client.host if websocket.client else "unknown",
        )
        return "invalid-api-key"
    return None


__all__ = [
    "APIKeyMiddleware",
    "verify_api_key",
    "verify_admin_api_key",
    "api_key_header",
    "websocket_rejection_reason",
]
