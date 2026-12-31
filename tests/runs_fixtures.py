"""
Shared by the coding-run test modules (issue #30): fixed instants so "older
than the policy" is arithmetic, and the strings a run is about.

Paths are opaque text to the store — it never probes the filesystem for them.
"""

from datetime import datetime, timedelta, timezone

#: A fixed instant. NOW is "today", well after anything seeded before it.
T0 = datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc)
NOW = T0 + timedelta(days=100)
DAY = timedelta(days=1)
RETENTION = timedelta(days=30)

WORKSPACE = r"C:\Users\me\proj"
OTHER_WORKSPACE = r"C:\Users\me\other"
PYTEST = "python -m pytest tests/ -q"
#: SHA-256 of a proposal patch. A hash is evidence, not a credential.
PATCH_HASH = "7c1f" * 16
REVISION = "3a1f9c2"
