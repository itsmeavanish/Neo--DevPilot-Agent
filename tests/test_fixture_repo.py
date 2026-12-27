"""
Tests for the ₹500 delivery fixture (tests/fixture_repo.py).

The fixture is a disposable git repository with three tests, exactly one of
which fails. It is the shared input for the Repair loop and the CI end-to-end
approval/rejection check, so its contract is checked the way those consumers
see it: real git in ``tmp_path``, argv only (no shell), on Windows and Linux
alike.
"""

import subprocess

import pytest

from tests.fixture_repo import make_fixture


def _git(fixture, *args: str) -> str:
    """Run git in the fixture repo without a shell and return its stdout."""
    return subprocess.run(
        ["git", *args],
        cwd=fixture.path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


class TestMakeFixture:
    def test_builds_a_clean_repo_with_exactly_one_commit(self, tmp_path):
        fixture = make_fixture(tmp_path)

        assert fixture.path == tmp_path
        assert _git(fixture, "status", "--porcelain") == ""
        assert _git(fixture, "rev-list", "--count", "HEAD").strip() == "1"

    def test_refuses_a_directory_that_is_already_a_repository(self, tmp_path):
        make_fixture(tmp_path)

        with pytest.raises(FileExistsError):
            make_fixture(tmp_path)

    def test_ignores_the_callers_git_context(self, tmp_path, monkeypatch):
        # Inside a git hook, GIT_DIR names the OUTER repository: an inherited
        # one would send the fixture's `git add` into that repository's index.
        outer = tmp_path / "outer-repository"
        repo_dir = tmp_path / "fixture"
        monkeypatch.setenv("GIT_DIR", str(outer))
        monkeypatch.setenv("GIT_INDEX_FILE", str(outer / "index"))

        fixture = make_fixture(repo_dir)

        assert not outer.exists()
        assert (repo_dir / ".git").is_dir()
        monkeypatch.delenv("GIT_DIR")
        monkeypatch.delenv("GIT_INDEX_FILE")
        assert _git(fixture, "rev-list", "--count", "HEAD").strip() == "1"
