"""The repository's files as git tracks them, for tests that scan the tree.

A guard that walked the working directory read whatever sat beneath its roots:
an untracked scratch file, an ignored build export, and anything it had
forgotten to prune by name — ``node_modules``, or in the main checkout every
nested worktree under ``.wt/``, each a stale checkout holding a copy of the
guard's own literals (issue #58). So a guard does not walk: it asks git, and
reads the tracked set, which is exactly what could ship. A nested worktree, a
dependency directory and an ignored file are invisible to it by construction,
whatever they are named.

A tracked path that is gone from the working tree (deleted, not yet staged) has
nothing to scan and is left out. No checkout at all is an error: a guard that
silently scans nothing passes forever.
"""

from __future__ import annotations

import functools
from collections.abc import Collection
from pathlib import Path, PurePosixPath

from tests.fixture_repo import git

#: The checkout these tests are part of. Resolved from this file, so it is the
#: worktree's own root — never the main checkout's when run from a nested one.
REPO_ROOT = Path(__file__).resolve().parents[1]


@functools.lru_cache(maxsize=None)
def _tracked_paths(repo: Path) -> tuple[PurePosixPath, ...]:
    """Every path in ``repo``'s index, repo-relative with ``/`` separators, in
    sorted order. One ``git ls-files`` per repository for the whole session:
    nothing in the suite stages files in this one."""
    try:
        listing = git(repo, "ls-files", "-z")
    except (OSError, RuntimeError) as exc:
        raise RuntimeError(
            f"tree-scanning guards need a git checkout of the repository at {repo}: {exc}"
        ) from exc
    return tuple(sorted(PurePosixPath(name) for name in listing.split("\0") if name))


def tracked_files(
    *under: str,
    suffixes: Collection[str] = (),
    names: Collection[str] = (),
    repo: Path = REPO_ROOT,
) -> list[Path]:
    """Tracked files on disk below the repo-relative ``under`` paths (the whole
    repository when there are none), in sorted order.

    A file matches when its suffix is in ``suffixes`` or its name is in
    ``names``; with neither given, every file does.
    """
    roots = tuple(PurePosixPath(part) for part in under)
    files = []
    for path in _tracked_paths(Path(repo)):
        if roots and not any(path.is_relative_to(root) for root in roots):
            continue
        if (suffixes or names) and path.suffix not in suffixes and path.name not in names:
            continue
        on_disk = repo / path
        if on_disk.is_file():
            files.append(on_disk)
    return files
