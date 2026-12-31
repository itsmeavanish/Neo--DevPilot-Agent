"""
JARVIS Main Application.

FastAPI application entry point.
"""

from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from jarvis import __version__
from jarvis.config import get_settings
from jarvis.api.v1.router import router as v1_router
from jarvis.api.v1.mobile.router import router as mobile_router
from jarvis.api.middleware.auth import APIKeyMiddleware
from jarvis.api.middleware.security import SecurityMiddleware, get_rate_limiter
from jarvis.core.logging import setup_logging, get_logger

logger = get_logger("jarvis.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    import asyncio

    settings = get_settings()

    # Startup
    setup_logging(level=settings.log_level)
    logger.info(f"Starting JARVIS v{__version__}")
    logger.info(f"Debug mode: {settings.debug}")

    # The configured keys are known values: wherever one appears in a log
    # line, an audit row or an SSE frame, it is shown as [REDACTED]. The
    # runtime override file is applied by get_settings(), so this covers it.
    from jarvis.security.redact import register_secret
    for configured in (settings.api_key, settings.freellm_api_key):
        register_secret(configured)

    # Persistent store: apply pending migrations (and the one-time legacy
    # import) now. Idempotent, and early — a broken migration should fail the
    # deploy here, not the first laptop that connects.
    from jarvis.storage import default_database
    applied = default_database().migrate()
    logger.info(f"Persistent store ready at {default_database().path} "
                f"({len(applied)} migration(s) applied)")

    # A run still `running` was being recorded by a process that no longer
    # exists. End it now, saying why, before anything reads it as live.
    from jarvis.storage.runs import RunRepository
    interrupted = RunRepository(default_database()).fail_interrupted()
    if interrupted:
        logger.warning(f"Ended {interrupted} run(s) still marked running by a previous process")

    # Initialize tools
    from jarvis.tools.registry import load_builtin_tools
    load_builtin_tools()
    logger.info("Tools loaded successfully")

    from jarvis.runtime_llm import set_runtime_ai_provider
    set_runtime_ai_provider("freellm")
    logger.info("AI: provider=freellm, url=%s", settings.freellm_api_url)

    # Agent heartbeat: application-level pings + staleness sweep so half-dead
    # sockets stop advertising 'online' and requests fail fast instead of
    # burning their full wait timeout.
    from jarvis.devices.agent_registry import get_agent_registry

    async def _heartbeat_loop():
        while True:
            try:
                registry = get_agent_registry()
                await registry.ping_all()
                registry.sweep_stale_agents(max_silence_seconds=120)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Heartbeat sweep error", exc_info=True)
            await asyncio.sleep(30)

    heartbeat_task = asyncio.create_task(_heartbeat_loop())

    # Run retention: what the policy says is old is pruned now, and daily.
    from jarvis.storage.run_retention import retention_loop
    retention_task = asyncio.create_task(retention_loop())

    yield

    # Shutdown
    heartbeat_task.cancel()
    retention_task.cancel()
    logger.info("Shutting down JARVIS")


def _cors_origins(settings) -> list[str]:
    """Explicit JARVIS_CORS_ORIGINS wins; otherwise '*' only while auth is
    open (dev). Once an Admin key is configured, browsers get no origins —
    native mobile apps are not affected by CORS."""
    raw = (settings.cors_origins or "").strip()
    if raw:
        return [o.strip() for o in raw.split(",") if o.strip()]
    return [] if settings.api_key else ["*"]


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()

    # Interactive API docs are a free attack-surface map on an authenticated
    # deployment — only expose them while auth is open (local dev).
    docs_enabled = not settings.api_key

    app = FastAPI(
        title="JARVIS",
        description="Autonomous Developer Operating System",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    # CORS middleware
    # allow_credentials=True with allow_origins=["*"] is invalid for browsers; mobile clients use headers, not cookies
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins(settings),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Admin key authentication
    app.add_middleware(APIKeyMiddleware)

    # Security middleware (rate limiting)
    app.add_middleware(SecurityMiddleware, rate_limiter=get_rate_limiter())

    # Include routers
    app.include_router(v1_router)

    # Include mobile compatibility routes at root level
    app.include_router(mobile_router, tags=["Mobile"])

    # Root endpoint
    @app.get("/", tags=["Root"])
    async def root():
        """Root endpoint with system info."""
        return {
            "status": "ok",
            "agent": "JARVIS",
            "version": __version__,
            "name": "JARVIS",
            "description": "Autonomous Developer Operating System",
            "docs": "/docs",
            "api": "/api/v1",
        }

    # Health endpoint at root level
    @app.get("/health", tags=["Health"])
    async def health():
        """Quick health check."""
        return {"status": "ok", "version": __version__}

    return app


# Create application instance
app = create_app()


def run():
    """Run the application with uvicorn."""
    import uvicorn
    settings = get_settings()

    uvicorn.run(
        "jarvis.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=settings.debug,
    )


if __name__ == "__main__":
    run()
