"""
Pytest configuration and fixtures for JARVIS tests.
"""

import sys
from pathlib import Path

# Make `jarvis` importable without installing the package — the single
# place every test file gets the path from.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
