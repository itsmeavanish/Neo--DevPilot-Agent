"""
Pytest configuration and fixtures for JARVIS tests.
"""

import os
import sys
import tempfile
from pathlib import Path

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
import asyncio
from typing import AsyncGenerator
from pathlib import Path

# Configure asyncio for pytest
@pytest.fixture(scope="session")
def event_loop():
    """Create an event loop for the test session."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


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
def with_admin_key(monkeypatch, fresh_data_dir):
    """Server requires the Admin key (see the `admin_key` fixture)."""
    from jarvis.config import get_settings

    monkeypatch.setenv("JARVIS_API_KEY", ADMIN_KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def temp_workflow_file(tmp_path: Path) -> Path:
    """Create a temporary workflow file for testing."""
    workflow_content = """
name: test-workflow
description: A test workflow
version: "1.0"

steps:
  - id: step1
    name: First Step
    type: tool
    tool: shell_execute
    params:
      command: echo "Hello"
  - id: step2
    name: Second Step
    type: tool
    tool: shell_execute
    params:
      command: echo "World"
    depends_on:
      - step1
"""
    workflow_file = tmp_path / "test_workflow.yaml"
    workflow_file.write_text(workflow_content)
    return workflow_file


@pytest.fixture
def sample_device_data() -> dict:
    """Sample device data for testing."""
    return {
        "id": "test-device-001",
        "name": "Test Device",
        "device_type": "desktop",
        "role": "worker",
        "host": "localhost",
        "port": 8080,
        "capabilities": {
            "tools": ["shell_execute", "file_read"],
            "max_concurrent_tasks": 4,
            "gpu_available": False,
            "memory_mb": 8192,
            "cpu_cores": 4,
        },
    }


@pytest.fixture
def sample_issue_data() -> dict:
    """Sample issue data for self-healing tests."""
    return {
        "id": "issue-001",
        "type": "port_conflict",
        "severity": "high",
        "source": "port_monitor",
        "description": "Port 3000 is already in use",
        "context": {
            "port": 3000,
            "pid": 12345,
            "process_name": "node",
        },
    }
