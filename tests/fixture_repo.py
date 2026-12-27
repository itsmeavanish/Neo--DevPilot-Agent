"""
The ₹500 delivery fixture: a disposable git repository with one failing test.

``make_fixture`` builds, in a temp directory, a tiny Python package whose
delivery-fee function returns the wrong fee for a ₹500 order. The repo holds
three pytest tests; exactly that one fails, and a one-line change fixes it.
The bug: free delivery starts strictly ABOVE Rs. 500 instead of AT Rs. 500.
No provider account or network is involved.

It is the shared input for two consumers: the Repair loop (a run whose test
command fails, then succeeds after one Repair) and the CI end-to-end
approval/rejection check. The intended fix travels as DATA — a file plus the
old and new text — so a scripted model can apply it without an LLM.

Rules for anyone editing the fixture content:

- Keep the fix OUT of the repository. The repo must not give the answer away;
  a model under Repair has to derive it from the failing test.
- ASCII only, LF line endings, POSIX separators in every path. The fixture
  must be byte-identical on Windows and on Linux CI.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_GIT_TIMEOUT_S = 60
_TEST_TIMEOUT_S = 120

# What the Repair loop sends down the Agent channel, as argv (no shell).
# `python` is on the Command policy allowlist, so it passes unchanged.
TEST_COMMAND = ("python", "-m", "pytest", "-q")
# The one test that fails before the fix, as a pytest node id.
FAILING_TEST = "tests/test_delivery.py::test_order_at_500_ships_free"


@dataclass(frozen=True)
class IntendedFix:
    """The fix as data: in ``file`` (repo-relative, POSIX), replace ``old``
    with ``new``. Both are single-line fragments without a line terminator,
    so the replacement holds whatever line endings the working tree has."""

    file: str
    old: str
    new: str

    def __post_init__(self) -> None:
        for fragment in (self.old, self.new):
            if "\r" in fragment or "\n" in fragment:
                raise ValueError(f"fix fragments must be single-line: {fragment!r}")


INTENDED_FIX = IntendedFix(
    file="shop/delivery.py",
    old="if order_total > FREE_DELIVERY_FROM:",
    new="if order_total >= FREE_DELIVERY_FROM:",
)

# Every tracked file of the fixture repo, keyed by its repo-relative POSIX path.
_REPO_FILES: dict[str, str] = {
    ".gitignore": "__pycache__/\n.pytest_cache/\n",
    "pyproject.toml": (
        "[project]\n"
        'name = "shop"\n'
        'version = "0.1.0"\n'
        "\n"
        "[tool.pytest.ini_options]\n"
        'pythonpath = ["."]\n'
        'testpaths = ["tests"]\n'
    ),
    "shop/__init__.py": "",
    "shop/delivery.py": (
        '"""Delivery fees for the shop."""\n'
        "\n"
        "FREE_DELIVERY_FROM = 500\n"
        "STANDARD_FEE = 40\n"
        "\n"
        "\n"
        "def delivery_fee(order_total: int) -> int:\n"
        '    """Return the delivery fee (in rupees) for an order."""\n'
        "    if order_total > FREE_DELIVERY_FROM:\n"
        "        return 0\n"
        "    return STANDARD_FEE\n"
    ),
    "tests/test_delivery.py": (
        '"""Orders of Rs. 500 or more ship free; smaller orders pay a flat fee."""\n'
        "\n"
        "from shop.delivery import delivery_fee\n"
        "\n"
        "\n"
        "def test_small_order_pays_the_standard_fee():\n"
        "    assert delivery_fee(499) == 40\n"
        "\n"
        "\n"
        "def test_order_at_500_ships_free():\n"
        "    assert delivery_fee(500) == 0\n"
        "\n"
        "\n"
        "def test_large_order_ships_free():\n"
        "    assert delivery_fee(501) == 0\n"
    ),
}


def _run(
    argv: list[str], cwd: Path, env: Mapping[str, str], timeout: float, check: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` in ``cwd`` without a shell: captured, UTF-8, time-bounded."""
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=timeout,
    )


def git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` without a shell, return its stdout, fail loudly.

    The tests use this same helper for their read-only checks: under a hook
    context a bare `git status` would silently report on the OUTER repository.
    """
    # Drop the caller's git context: inside a hook GIT_DIR / GIT_INDEX_FILE
    # point at the OUTER repository, and `git add` would stage into it.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        return _run(["git", *args], repo, env, _GIT_TIMEOUT_S, check=True).stdout
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"git {' '.join(args)} failed:\n{exc.stderr}") from exc


@dataclass(frozen=True)
class FixtureRepo:
    """A built fixture: where the repository lives, how to exercise it, and
    what a correct Repair looks like."""

    path: Path
    test_command: tuple[str, ...]
    failing_test: str
    intended_fix: IntendedFix

    @property
    def file_to_change(self) -> Path:
        """Absolute path of the file the fix edits."""
        return self.path / self.intended_fix.file


def make_fixture(root: Path) -> FixtureRepo:
    """Build the fixture repository at ``root`` and return its handle.

    ``root`` is ``tmp_path``, or a fresh subdirectory of it when the caller
    needs scratch space outside the repository.
    """
    if (root / ".git").exists():
        raise FileExistsError(f"make_fixture needs a fresh directory, not a repository: {root}")
    for name, content in _REPO_FILES.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # Bytes, not write_text: text mode would turn LF into CRLF on Windows.
        target.write_bytes(content.encode("utf-8"))

    git(root, "-c", "init.defaultBranch=main", "init", "--quiet")
    # Local config. A CI runner has no global identity, and a dev machine may
    # have a global signing key, line-ending setting, or hooks path that the
    # fixture must neither depend on nor be blocked by.
    git(root, "config", "user.name", "Jarvis Fixture")
    git(root, "config", "user.email", "jarvis-fixture@example.invalid")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "config", "core.autocrlf", "false")
    # Hooks live in an empty directory of the fixture's own: none run here.
    (root / ".git" / "no-hooks").mkdir()
    git(root, "config", "core.hooksPath", ".git/no-hooks")
    git(root, "add", "--", *_REPO_FILES)
    git(root, "commit", "--quiet", "-m", "Add the shop package with a delivery-fee rule and tests")
    return FixtureRepo(
        path=root, test_command=TEST_COMMAND, failing_test=FAILING_TEST, intended_fix=INTENDED_FIX
    )


def run_tests(fixture: FixtureRepo) -> subprocess.CompletedProcess[str]:
    """Run the fixture's test command in its repository and return the result.

    argv only, no shell. The command's leading ``python`` is swapped for the
    interpreter running this process, so the fixture is exercised by the same
    pytest — ``python`` on PATH may be a different install.
    """
    # The fixture's own run must be hermetic: a caller's PYTEST_ADDOPTS (say,
    # --junitxml from CI) would change its output and dirty its tree, and any
    # third-party plugin installed in the caller's interpreter would run its
    # session hooks inside it. The fixture needs no plugins at all.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return _run([sys.executable, *fixture.test_command[1:]], fixture.path, env, _TEST_TIMEOUT_S)


def apply_fix(fixture: FixtureRepo) -> None:
    """Apply the intended fix to the working tree. Nothing is committed."""
    target = fixture.file_to_change
    data = target.read_bytes()
    old = fixture.intended_fix.old.encode("utf-8")
    if data.count(old) != 1:
        raise ValueError(
            f"expected exactly one occurrence of {fixture.intended_fix.old!r} in {target}"
        )
    target.write_bytes(data.replace(old, fixture.intended_fix.new.encode("utf-8")))
