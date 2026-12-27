"""The suite must never touch the developer's real home directory.

`~/.jarvis` holds the owner's runtime LLM overrides, GitHub token and pairing
state. Readers resolve it through ``Path.home()`` (some bind the path at import
time), so ``conftest.py`` redirects HOME/USERPROFILE to a session temp dir
before any ``jarvis`` import. This module pins that redirect, because losing it
silently rewrote the real ``llm_runtime.json`` to a stub (issue #46).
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
