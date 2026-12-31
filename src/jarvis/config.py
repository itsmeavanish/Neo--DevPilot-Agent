"""
JARVIS Configuration.

Loads settings from environment variables and .env file.
"""

from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings
from pydantic import Field, field_validator


class Settings(BaseSettings):
    """Application settings loaded from environment."""

    # Admin key: the owner's credential (sent as X-API-Key). The env var keeps
    # its historical name JARVIS_API_KEY for deployed configs and the Laptop Agent.
    api_key: str = Field(default="", description="Admin key — the owner's credential")
    require_api_key: bool = Field(
        default=False,
        description="Fail closed (503) when no Admin key is configured",
    )
    api_host: str = Field(default="0.0.0.0", description="API host")
    api_port: int = Field(default=8000, description="API port")
    debug: bool = Field(default=False, description="Debug mode")

    # CORS / docs exposure
    cors_origins: str = Field(
        default="",
        description=(
            "Comma-separated allowed CORS origins. Empty = decide automatically: "
            "'*' when no API key is configured (dev), no browser origins when one is "
            "(production). Native mobile apps are not affected by CORS."
        ),
    )

    # LLM Settings
    llm_provider: str = Field(default="freellm", description="LLM provider: freellm, ollama, copilot")
    ollama_host: str = Field(default="http://localhost:11434", description="Ollama server URL")
    ollama_model: str = Field(default="llama3.2:1b", description="Default Ollama model (use :1b for low RAM)")
    embedding_model: str = Field(default="nomic-embed-text", description="Embedding model")

    # Copilot Settings
    copilot_timeout: int = Field(default=120, description="Copilot CLI timeout in seconds")

    # FreeLLM Settings
    freellm_api_key: str = Field(default="", description="FreeLLM API key")
    freellm_api_url: str = Field(default="https://neo-devpilot-agent.onrender.com/v1", description="FreeLLM API base URL")
    freellm_model: str = Field(default="auto", description="FreeLLM model to use")

    # Database Settings (Phase 2)
    # No default URL: a committed password is not a secret. Set
    # JARVIS_DATABASE_URL to enable PostgreSQL; memory falls back to SQLite.
    database_url: str | None = Field(
        default=None,
        description="PostgreSQL connection URL (no default — set JARVIS_DATABASE_URL)"
    )
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URL"
    )

    # Kafka Settings
    kafka_bootstrap_servers: str = Field(
        default="localhost:9092",
        description="Kafka bootstrap servers"
    )
    kafka_enabled: bool = Field(
        default=True,
        description="Enable Kafka event streaming"
    )

    # Execution Settings
    command_timeout: int = Field(default=60, description="Default command timeout (seconds)")
    max_plan_steps: int = Field(default=20, description="Maximum steps in a plan")

    # Security Settings
    sandbox_enabled: bool = Field(default=True, description="Enable command sandboxing")
    approval_required: bool = Field(default=True, description="Require approval for high-risk ops")
    hmac_strict: bool = Field(
        default=True,
        description=(
            "Refuse unsigned frames from agents. On since #24 — every agent signs. "
            "Set JARVIS_HMAC_STRICT=false only to let a pre-signing agent through"
        ),
    )

    # Agent Loop Settings
    agent_max_steps: int = Field(default=10, description="Max ReAct loop iterations per turn")
    agent_step_timeout: int = Field(default=60, description="Timeout per tool execution in agent loop")

    # Coding runs
    run_retention_days: int = Field(
        default=30,
        ge=1,
        le=36500,
        description=(
            "How long a Run is kept after nothing last happened to it. Pruned at "
            "startup and daily. Zero would delete every run and is refused; so is "
            "anything a hundred years or more, which no interval could hold."
        ),
    )

    # Model Router
    model_router_enabled: bool = Field(default=True, description="Enable automatic model tier routing")

    # Paths
    data_dir: Path = Field(default=Path("./data"), description="Data directory")
    log_level: str = Field(default="INFO", description="Logging level")

    model_config = {
        "env_prefix": "JARVIS_",
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    @field_validator("api_key", mode="after")
    @classmethod
    def _trim_admin_key(cls, value: str) -> str:
        """Whitespace is never part of the Admin key. A value that is only
        whitespace is "not configured" — not a secret that only a blank header
        would match — and a pasted value with padding still authenticates."""
        return value.strip()


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    s = Settings()
    try:
        import json
        from pathlib import Path
        from jarvis.core.logging import get_logger
        config_path = Path.home() / ".jarvis" / "llm_runtime.json"
        if config_path.exists():
            runtime = json.loads(config_path.read_text(encoding="utf-8"))
            overrides = [
                k for k, v in runtime.items()
                if hasattr(s, k) and v is not None and getattr(s, k) != v
            ]
            for k, v in runtime.items():
                if hasattr(s, k) and v is not None:
                    setattr(s, k, v)
            if overrides:
                get_logger("jarvis.config").info(
                    "Runtime overrides from %s: %s", config_path, ", ".join(overrides)
                )
    except Exception as e:
        try:
            get_logger("jarvis.config").warning(
                "Failed to apply runtime overrides from %s: %s", config_path, e
            )
        except Exception:
            pass
    return s


__all__ = ["Settings", "get_settings"]
