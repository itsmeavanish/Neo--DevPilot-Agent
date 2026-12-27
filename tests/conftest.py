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
