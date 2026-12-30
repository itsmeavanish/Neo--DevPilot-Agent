"""The tree-scanning guards read the repository through ``tests.repo_tree``.
This module pins what that helper hands them and what it keeps from them
(issue #58)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_repo import git
from tests.repo_tree import tracked_files


@pytest.fixture(scope="module")
def tiny_repo(tmp_path_factory) -> Path:
    """Five tracked files, surrounded by what git would never pack: an
    untracked file, a nested worktree's stale copy of a guard, a
    ``node_modules``, an ignored directory."""
    repo = tmp_path_factory.mktemp("tiny-repo")
    tracked = {
        ".gitignore": "ignored/\n",
        "src/.env.example": "JARVIS_API_KEY=\n",
        "src/kept.py": "x = 1\n",
        "src/notes.txt": "tracked, but not source\n",
        "src_extra/other.py": "x = 2\n",
    }
    for name, content in tracked.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    for stray in (
        "src/untracked.py",
        ".wt/fake/tests/test_lockdown.py",
        "node_modules/pkg/index.js",
        "ignored/x.py",
    ):
        path = repo / stray
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not in the index\n", encoding="utf-8")
    git(repo, "-c", "init.defaultBranch=main", "init", "--quiet")
    git(repo, "add", "--", *tracked)
    return repo


class TestTrackedFiles:
    def test_only_what_git_tracks_is_listed_however_it_is_named(self, tiny_repo):
        """The weakness this replaces: a guard walked the working directory and
        read whatever sat beneath its roots — an untracked scratch file, an
        ignored build export, anything it had forgotten to prune by name — as
        if it were source, so it failed on files nobody would commit. What is
        not in the index is not a guard's business, whatever it is called."""
        expected = (
            ".gitignore", "src/.env.example", "src/kept.py", "src/notes.txt", "src_extra/other.py",
        )
        assert set(tracked_files(repo=tiny_repo)) == {tiny_repo / name for name in expected}

    def test_under_and_the_suffixes_narrow_within_the_tracked_set(self, tiny_repo):
        """``under`` is whole path components, so ``src`` does not reach
        ``src_extra``; a suffix or a file name then picks among what is left."""
        assert tracked_files("src", suffixes={".py"}, repo=tiny_repo) == [
            tiny_repo / "src" / "kept.py"
        ]
        assert tracked_files("src", suffixes={".py"}, names={".env.example"}, repo=tiny_repo) == [
            tiny_repo / "src" / ".env.example",
            tiny_repo / "src" / "kept.py",
        ]

    def test_a_tracked_file_gone_from_the_working_tree_is_left_out(self, tiny_repo):
        """Deleted, not yet staged: nothing to scan, and no crash either."""
        kept = tiny_repo / "src" / "kept.py"
        content = kept.read_bytes()
        kept.unlink()
        try:
            assert tracked_files("src", suffixes={".py"}, repo=tiny_repo) == []
        finally:
            kept.write_bytes(content)

    def test_without_a_checkout_it_fails_loudly_rather_than_scan_nothing(self, tmp_path):
        with pytest.raises(RuntimeError, match="git checkout"):
            tracked_files(repo=tmp_path)
