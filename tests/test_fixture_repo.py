"""
Tests for the ₹500 delivery fixture (tests/fixture_repo.py).

The fixture is a disposable git repository with three tests, exactly one of
which fails. It is the shared input for the Repair loop and the CI end-to-end
approval/rejection check, so its contract is checked the way those consumers
see it: real git and a real pytest run in ``tmp_path``, argv only (no shell),
on Windows and Linux alike.
"""

import re
import subprocess

import pytest

from jarvis.security.command_policy import assess_agent_command
from tests.fixture_repo import make_fixture, run_tests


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


def _tally(output: str) -> dict[str, int]:
    """Counts from pytest's final summary line, e.g. {"failed": 1, "passed": 2}."""
    summary = output.strip().splitlines()[-1]
    return {word: int(count) for count, word in re.findall(r"(\d+) (failed|passed)", summary)}


def _failed_ids(output: str) -> list[str]:
    """Node ids from pytest's `FAILED <id>` summary lines."""
    return re.findall(r"^FAILED (\S+)", output, flags=re.MULTILINE)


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


class TestTestCommand:
    def test_fails_with_exactly_the_delivery_test(self, tmp_path):
        fixture = make_fixture(tmp_path)

        result = run_tests(fixture)

        assert result.returncode == 1
        assert _tally(result.stdout) == {"failed": 1, "passed": 2}
        assert _failed_ids(result.stdout) == [fixture.failing_test]

    def test_passes_the_command_policy_on_both_platforms(self, tmp_path):
        # The Repair loop sends it down the paired command path, where the
        # Command policy screens it as an agent command before anything runs.
        fixture = make_fixture(tmp_path)

        for platform in ("windows", "posix"):
            decision, parsed = assess_agent_command(" ".join(fixture.test_command), platform)

            assert decision.allowed, decision.reason
            assert parsed.argv == fixture.test_command

    def test_running_the_tests_leaves_the_tree_clean(self, tmp_path):
        fixture = make_fixture(tmp_path)

        run_tests(fixture)

        assert _git(fixture, "status", "--porcelain") == ""
