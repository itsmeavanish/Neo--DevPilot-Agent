"""
Pytest configuration and fixtures for JARVIS tests.
"""

import logging
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

# Tests must never read or write the developer's real ~/.jarvis (runtime LLM
# overrides, GitHub token, pairing state). Every reader resolves it through
# Path.home() — several bind the path at import time — so the home directory is
# redirected to a session temp dir BEFORE any jarvis module is imported. On
# Windows Path.home() follows USERPROFILE; git and other tools follow HOME.
_REAL_HOME = Path.home()
_TEST_HOME = Path(tempfile.mkdtemp(prefix="jarvis-test-home-"))  # left in place for debugging failed runs
os.environ["JARVIS_TEST_REAL_HOME"] = str(_REAL_HOME)
os.environ["JARVIS_TEST_HOME"] = str(_TEST_HOME)
for _var in ("HOME", "USERPROFILE"):
    os.environ[_var] = str(_TEST_HOME)

# Make `jarvis` importable without installing the package — the single
# place every test file gets the path from.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

# Tests must never read the working directory's `.env` either (#58). Settings
# are pydantic BaseSettings: they load one from wherever the process was
# started — under pytest the repo root, i.e. the developer's own overrides — so
# a test asserting a default asserted their `.env` instead. Switched off here,
# once, before any test module (or any jarvis module it imports) can call
# `get_settings()`. A test that needs a value sets it: an env var plus
# `get_settings.cache_clear()`, or an explicit `Settings(_env_file=...)`, which
# still wins over this. (`model_config` is read when a Settings is built, so
# unlike a field default this class attribute does take effect.)
from jarvis.config import Settings

Settings.model_config["env_file"] = None


# ─────────────────────────────────────────────────────────────────────────────
# Admin-key fixtures (shared by the security suites)
#
# Settings are pydantic BaseSettings: drive them via env vars + cache_clear().
# Monkeypatching class attrs on the settings object does nothing.
# ─────────────────────────────────────────────────────────────────────────────

ADMIN_KEY = "test-secret-key-123"


@pytest.fixture()
def fresh_data_dir(tmp_path, monkeypatch):
    """Point the data dir at a temp dir via env so credential files never
    leak into ./data."""
    from jarvis.config import get_settings

    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture()
def no_admin_key(monkeypatch, fresh_data_dir):
    """Server has no Admin key configured (open-dev mode)."""
    from jarvis.config import get_settings

    monkeypatch.delenv("JARVIS_API_KEY", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def admin_key():
    """The Admin key that `with_admin_key` configures on the server."""
    return ADMIN_KEY


@pytest.fixture()
def live_client(fresh_data_dir, no_admin_key):
    """A context-managed client. Its WebSocket sessions and HTTP requests
    share one event loop, so a phone request can travel through the
    registry to a fake agent on an open socket and back — which the plain
    per-request client cannot do."""
    from jarvis.main import app
    with TestClient(app) as client:
        yield client


@pytest.fixture()
def with_admin_key(monkeypatch, fresh_data_dir):
    """Server requires the Admin key (see the `admin_key` fixture)."""
    from jarvis.config import get_settings

    monkeypatch.setenv("JARVIS_API_KEY", ADMIN_KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ─────────────────────────────────────────────────────────────────────────────
# The real app's rate limiter
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def untouched_rate_limit_budget():
    """Start every test with an untouched rate-limit budget.

    Every TestClient request comes from the same IP (`testclient`) and the
    limiter is a process-global 60-a-minute bucket, so without this the 61st
    HTTP request anywhere in a session is refused with 429 — whichever test
    happens to send it, which is not a property of that test. The limiter
    itself is not under test here; a test of it would build its own
    `RateLimiter`.
    """
    from jarvis.api.middleware.security import get_rate_limiter

    limiter = get_rate_limiter()
    limiter.minute_requests.clear()
    limiter.hour_requests.clear()
    yield


@pytest.fixture()
def isolated_home(fresh_data_dir, monkeypatch):
    """`~/.jarvis` and the working directory point at a temp dir, so the
    runtime LLM config written by POST /project/ai/keys (or read at startup)
    never touches the shared test home and nothing in a local .env can leak in.

    Two homes matter: `runtime_llm` bound its path at import time, while
    `get_settings()` resolves `Path.home()` on every call."""
    import jarvis.runtime_llm as runtime_llm
    from jarvis.config import get_settings

    monkeypatch.setenv("USERPROFILE", str(fresh_data_dir))
    monkeypatch.setenv("HOME", str(fresh_data_dir))
    monkeypatch.chdir(fresh_data_dir)
    runtime_file = fresh_data_dir / ".jarvis" / "llm_runtime.json"
    monkeypatch.setattr(runtime_llm, "_CONFIG_PATH", runtime_file)
    get_settings.cache_clear()
    yield runtime_file
    get_settings.cache_clear()


# ─────────────────────────────────────────────────────────────────────────────
# Log capture for the suites that assert on jarvis log lines
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture()
def jarvis_logs(caplog):
    """Every jarvis logger's records, for the duration of one test.

    A jarvis logger is detached from the root the first time its module is
    imported — `get_logger` gives it its own handler and `propagate = False` —
    and the app's startup detaches the `jarvis` parent too. So propagation is
    switched on for the whole chain here, and put back afterwards.

    The modules whose log lines the suites assert on are imported BEFORE that:
    a logger first created by an import inside a test body would detach itself
    after this fixture had run, and caplog would then see nothing whenever the
    test was run on its own — it passed only when an earlier test happened to
    have imported the module first. Import a new module here when a test starts
    asserting on its log lines."""
    import jarvis.api.v1.pairing  # noqa: F401
    import jarvis.devices.agent_registry  # noqa: F401

    loggers = [
        logger
        for name, logger in logging.Logger.manager.loggerDict.items()
        if name.startswith("jarvis") and isinstance(logger, logging.Logger)
    ]
    saved = [(logger, logger.propagate) for logger in loggers]
    for logger, _propagate in saved:
        logger.propagate = True
    yield caplog
    for logger, propagate in saved:
        logger.propagate = propagate
