"""
Tests for the ₹500 delivery fixture (tests/fixture_repo.py).

The fixture is a disposable git repository with three tests, exactly one of
which fails. It is the shared input for the Repair loop and the CI end-to-end
approval/rejection check, so its contract is checked the way those consumers
see it: real git and a real pytest run in ``tmp_path``, argv only (no shell),
on Windows and Linux alike.
"""

import re

import pytest

from jarvis.security.command_policy import assess_agent_command
from tests.fixture_repo import IntendedFix, apply_fix, git, make_fixture, run_tests


def _status(fixture) -> list[str]:
    """`git status --porcelain` entries, untracked files included: a caller's
    `status.showUntrackedFiles=no` must not make a clean tree vacuous."""
    return git(fixture.path, "status", "--porcelain", "--untracked-files=all").splitlines()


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
        assert _status(fixture) == []
        assert git(fixture.path, "rev-list", "--count", "HEAD").strip() == "1"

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
        assert git(fixture.path, "rev-list", "--count", "HEAD").strip() == "1"
        assert _status(fixture) == []

    def test_ignores_a_failing_global_pre_commit_hook(self, tmp_path, monkeypatch):
        # A dev machine may route every repository through a global
        # core.hooksPath (say, a corporate pre-commit). The fixture must not
        # depend on that hook existing, let alone passing.
        home = tmp_path / "home"
        hooks = home / "hooks"
        hooks.mkdir(parents=True)
        home.joinpath(".gitconfig").write_text(
            f'[core]\n\thooksPath = "{hooks.as_posix()}"\n', encoding="utf-8"
        )
        (hooks / "pre-commit").write_bytes(b"#!/bin/sh\nexit 1\n")
        (hooks / "pre-commit").chmod(0o755)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))

        # Precondition: here the hook really blocks a commit in a plain
        # repository, so the fixture's success below is not a vacuous pass.
        plain = tmp_path / "plain"
        plain.mkdir()
        git(plain, "init", "--quiet")
        with pytest.raises(RuntimeError):
            git(
                plain, "-c", "user.name=T", "-c", "user.email=t@e.invalid",
                "commit", "--allow-empty", "-m", "blocked by the hook",
            )

        fixture = make_fixture(tmp_path / "fixture")

        assert git(fixture.path, "rev-list", "--count", "HEAD").strip() == "1"
        assert _status(fixture) == []


class TestRunTests:
    def test_fails_with_exactly_the_delivery_test(self, tmp_path):
        fixture = make_fixture(tmp_path)

        result = run_tests(fixture)

        assert result.returncode == 1
        assert _tally(result.stdout) == {"failed": 1, "passed": 2}
        assert _failed_ids(result.stdout) == [fixture.failing_test]

    def test_passes_the_command_policy_on_both_platforms(self, tmp_path):
        # The Repair loop sends it down the Agent channel, where the
        # Command policy screens it as an agent command before anything runs.
        fixture = make_fixture(tmp_path)

        for platform in ("windows", "posix"):
            decision, parsed = assess_agent_command(" ".join(fixture.test_command), platform)

            assert decision.allowed, decision.reason
            assert parsed.argv == fixture.test_command

    def test_running_the_tests_leaves_the_tree_clean(self, tmp_path):
        fixture = make_fixture(tmp_path)

        run_tests(fixture)

        assert _status(fixture) == []


class TestIntendedFix:
    def test_makes_all_three_pass(self, tmp_path):
        fixture = make_fixture(tmp_path)

        apply_fix(fixture)
        result = run_tests(fixture)

        assert result.returncode == 0
        assert _tally(result.stdout) == {"passed": 3}

    def test_is_a_one_line_change_to_the_declared_file(self, tmp_path):
        fixture = make_fixture(tmp_path)

        apply_fix(fixture)

        assert git(fixture.path, "diff", "--numstat").splitlines() == [
            f"1\t1\t{fixture.intended_fix.file}"
        ]

    @pytest.mark.parametrize("terminator", ["\r", "\n"])
    def test_rejects_a_fragment_with_a_line_terminator(self, terminator):
        # The byte-level replacement must hold on an LF or a CRLF tree alike.
        with pytest.raises(ValueError, match="single-line"):
            IntendedFix(
                file="shop/delivery.py",
                old="if order_total > FREE_DELIVERY_FROM:",
                new="if order_total >= FREE_DELIVERY_FROM:" + terminator,
            )


class TestPortability:
    def test_tracked_files_are_ascii_with_lf_line_endings(self, tmp_path):
        fixture = make_fixture(tmp_path)

        tracked = git(fixture.path, "ls-files").splitlines()

        assert tracked, "the fixture must track its files"
        for name in tracked:
            content = (tmp_path / name).read_bytes()
            assert content.isascii(), name
            assert b"\r" not in content, name

    def test_ids_and_paths_use_posix_separators(self, tmp_path):
        fixture = make_fixture(tmp_path)

        assert "\\" not in fixture.failing_test
        assert "\\" not in fixture.intended_fix.file
        assert fixture.file_to_change == tmp_path / "shop" / "delivery.py"
        assert fixture.file_to_change.is_file()

    def test_the_repo_does_not_give_the_fix_away(self, tmp_path):
        # A model under Repair has to derive the fix from the failing test.
        fixture = make_fixture(tmp_path)

        for name in git(fixture.path, "ls-files").splitlines():
            content = (tmp_path / name).read_text(encoding="utf-8")
            assert fixture.intended_fix.new not in content, name
            assert ">=" not in content, name
        assert fixture.intended_fix.old in fixture.file_to_change.read_text(encoding="utf-8")
