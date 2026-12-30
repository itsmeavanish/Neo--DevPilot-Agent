"""The suite must never read the developer's local state: the real home
directory, and the working directory's ``.env``.

`~/.jarvis` holds the owner's runtime LLM overrides, GitHub token and pairing
state. Readers resolve it through ``Path.home()`` (some bind the path at import
time), so ``conftest.py`` redirects HOME/USERPROFILE to a session temp dir
before any ``jarvis`` import. This module pins that redirect, because losing it
silently rewrote the real ``llm_runtime.json`` to a stub (issue #46).

The other local file is ``.env``: pydantic Settings load one from the working
directory, which under pytest is the repo root — the developer's own overrides,
which turned four signing tests red locally while CI was green on identical
content (issue #58). ``conftest.py`` switches that source off for the whole
session.
"""

from __future__ import annotations

import os
from pathlib import Path

from jarvis.auth import github_token_store
from jarvis.runtime_llm import _CONFIG_PATH, get_runtime_llm


def _real_home() -> Path:
    return Path(os.environ["JARVIS_TEST_REAL_HOME"])


def _test_home() -> Path:
    return Path(os.environ["JARVIS_TEST_HOME"])


class TestHomeIsolated:
    def test_home_is_redirected_to_the_session_temp_dir(self):
        assert _real_home() != _test_home()
        assert Path.home() == _test_home()

    def test_every_dot_jarvis_path_is_under_the_test_home(self):
        # The test home is a temp dir, which on Windows sits INSIDE the real
        # home tree — so "not under the real home" is not the property. The
        # property is: under the test home, and not the real ~/.jarvis path.
        real_dot_jarvis = _real_home() / ".jarvis"
        for label, path in [
            ("runtime_llm._CONFIG_PATH", _CONFIG_PATH),
            ("github_token_store._TOKEN_FILE", github_token_store._TOKEN_FILE),
            ("github_token_store._USERNAME_FILE", github_token_store._USERNAME_FILE),
        ]:
            assert path.is_relative_to(_test_home()), f"{label} escapes the test home: {path}"
            assert not path.is_relative_to(real_dot_jarvis), f"{label} points at the real ~/.jarvis: {path}"

    def test_runtime_overrides_come_from_the_test_home_not_the_real_one(self):
        # The real file carries the owner's overrides; an untouched test home
        # has no file at all, so nothing of theirs can leak into the suite.
        assert not _CONFIG_PATH.exists()
        assert get_runtime_llm() == {}


class TestSessionHomeIsShared:
    """The session temp home is one directory for every test. A test that
    changes the runtime LLM config must do so in a home of its own
    (`isolated_home`): the file left in the shared one is what every later
    test reads — and what the app boots with. One test in test_lockdown.py
    once did without, and decided the key for the rest of the session."""

    def test_saving_the_llm_key_leaves_the_shared_home_alone(self, with_admin_key, admin_key, isolated_home):
        import json

        from fastapi.testclient import TestClient

        from jarvis.main import app

        shared = _test_home() / ".jarvis" / "llm_runtime.json"
        before = shared.read_bytes() if shared.exists() else None

        response = TestClient(app).post(
            "/project/ai/keys",
            json={"freellm_api_key": "fake-owner-key", "freellm_api_url": "https://router.example/v1"},
            headers={"X-API-Key": admin_key},
        )

        assert response.status_code == 200
        saved = json.loads(isolated_home.read_text(encoding="utf-8"))
        assert saved["freellm_api_key"] == "fake-owner-key"  # it went to the home of this test
        after = shared.read_bytes() if shared.exists() else None
        assert after == before  # and nowhere else


class TestDotEnvIsNotRead:
    """Settings are pydantic BaseSettings: without the redirect they load a
    `.env` from the working directory, and a test asserting a default asserts
    the developer's overrides instead (issue #58)."""

    def test_a_dot_env_in_the_working_directory_is_not_read(self, tmp_path, monkeypatch):
        from jarvis.config import get_settings

        (tmp_path / ".env").write_text("JARVIS_HMAC_STRICT=false\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("JARVIS_HMAC_STRICT", raising=False)
        get_settings.cache_clear()
        try:
            assert get_settings().hmac_strict is True
        finally:
            get_settings.cache_clear()
