"""
Persistent store (issue #20): the SQLite migration runner, the DB-backed device
credential store, and the phone-session repository.

Seams under test (pre-agreed in the ticket): the migration runner, the
credential store, the session repository against a tmp-path database. Tests
observe the store through its public API; where the assertion is about the file
itself ("tokens are never stored in plaintext") they read the raw bytes.
"""

from contextlib import contextmanager
from typing import Iterator

import sqlite3

import pytest

from jarvis.config import get_settings
from jarvis.storage import (
    Database,
    Migration,
    MigrationError,
    default_database,
    default_database_path,
)


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Point the data dir at a temp dir via env + a settings-cache reset
    (pydantic-settings reads env, not monkeypatched class attrs), so nothing
    leaks into ./data."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@contextmanager
def _open_raw(path) -> Iterator[sqlite3.Connection]:
    """A plain connection, outside the store's own API, to observe the file."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _recorded(conn) -> dict[int, str]:
    """version -> name, as recorded in the bookkeeping table."""
    return {row["version"]: row["name"] for row in conn.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version"
    )}


def _ledger(conn) -> list[str]:
    return [row[0] for row in conn.execute("SELECT note FROM ledger ORDER BY rowid")]


# Two tiny migrations: the second depends on the first (it inserts into the
# table the first creates), so the recorded rows reveal the order they ran in.
LEDGER_MIGRATIONS = (
    Migration(
        1,
        "create_ledger",
        statements=("CREATE TABLE ledger (id INTEGER PRIMARY KEY, note TEXT NOT NULL)",),
    ),
    Migration(2, "seed_ledger", statements=("INSERT INTO ledger (note) VALUES ('second')",)),
)


class TestMigrationRunner:
    def test_fresh_database_applies_migrations_in_order_and_records_them(self, tmp_path):
        db = Database(tmp_path / "nested" / "jarvis.db", migrations=LEDGER_MIGRATIONS)

        applied = db.migrate()

        assert [m.version for m in applied] == [1, 2]
        with _open_raw(db.path) as conn:
            assert _recorded(conn) == {1: "create_ledger", 2: "seed_ledger"}
            assert _ledger(conn) == ["second"]

    def test_rerunning_is_a_noop(self, tmp_path):
        path = tmp_path / "jarvis.db"
        Database(path, migrations=LEDGER_MIGRATIONS).migrate()

        again = Database(path, migrations=LEDGER_MIGRATIONS).migrate()

        assert again == []
        with _open_raw(path) as conn:
            assert _recorded(conn) == {1: "create_ledger", 2: "seed_ledger"}
            assert _ledger(conn) == ["second"]  # the seed did not run a second time

    def test_existing_database_gets_only_the_pending_migrations(self, tmp_path):
        path = tmp_path / "jarvis.db"
        Database(path, migrations=LEDGER_MIGRATIONS[:1]).migrate()

        applied = Database(path, migrations=LEDGER_MIGRATIONS).migrate()

        assert [m.version for m in applied] == [2]
        with _open_raw(path) as conn:
            assert _recorded(conn) == {1: "create_ledger", 2: "seed_ledger"}
            assert _ledger(conn) == ["second"]

    def test_failing_migration_rolls_back_its_transaction(self, tmp_path):
        path = tmp_path / "jarvis.db"
        broken = LEDGER_MIGRATIONS + (
            Migration(
                3,
                "half_written",
                statements=(
                    "CREATE TABLE half_written (id INTEGER PRIMARY KEY)",
                    "INSERT INTO ledger (note) VALUES ('third')",
                    "THIS IS NOT SQL",
                ),
            ),
        )
        with pytest.raises(MigrationError, match="3 \\(half_written\\)"):
            Database(path, migrations=broken).migrate()

        with _open_raw(path) as conn:
            # Nothing from migration 3 survived; migrations 1-2 did.
            assert _recorded(conn) == {1: "create_ledger", 2: "seed_ledger"}
            assert _ledger(conn) == ["second"]
            assert "half_written" not in {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }

        # Once fixed, the next start picks up where it stopped.
        fixed = LEDGER_MIGRATIONS + (
            Migration(3, "third_row", statements=("INSERT INTO ledger (note) VALUES ('third')",)),
        )
        applied = Database(path, migrations=fixed).migrate()
        assert [m.version for m in applied] == [3]
        with _open_raw(path) as conn:
            assert _recorded(conn) == {1: "create_ledger", 2: "seed_ledger", 3: "third_row"}
            assert _ledger(conn) == ["second", "third"]

    def test_database_newer_than_this_build_is_rejected(self, tmp_path):
        """A build must not run blind against a schema it does not know."""
        path = tmp_path / "jarvis.db"
        Database(path, migrations=LEDGER_MIGRATIONS).migrate()
        with _open_raw(path) as conn:
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) "
                "VALUES (99, 'from_a_newer_build', 'x')"
            )
            conn.commit()

        with pytest.raises(MigrationError, match="99"):
            Database(path, migrations=LEDGER_MIGRATIONS).migrate()

    def test_gap_in_history_is_rejected(self, tmp_path):
        """A later migration recorded while an earlier one is missing means the
        history was tampered with or restored partially — never paper over it."""
        path = tmp_path / "jarvis.db"
        Database(path, migrations=LEDGER_MIGRATIONS).migrate()
        with _open_raw(path) as conn:
            conn.execute("DELETE FROM schema_migrations WHERE version = 1")
            conn.commit()

        with pytest.raises(MigrationError, match="inconsistent"):
            Database(path, migrations=LEDGER_MIGRATIONS).migrate()

    def test_migration_list_must_have_strictly_increasing_versions(self, tmp_path):
        duplicated = LEDGER_MIGRATIONS + (
            Migration(2, "shadowed", statements=("INSERT INTO ledger (note) VALUES ('never')",)),
        )

        with pytest.raises(MigrationError, match="strictly increasing"):
            Database(tmp_path / "jarvis.db", migrations=duplicated).migrate()


class TestDefaultDatabase:
    def test_path_follows_the_configured_data_dir(self, data_dir):
        assert default_database_path() == data_dir / "jarvis.db"

        with default_database().connection():
            pass

        assert (data_dir / "jarvis.db").is_file()

    def test_one_handle_per_data_dir(self, data_dir, tmp_path, monkeypatch):
        first = default_database()
        assert default_database() is first

        elsewhere = tmp_path / "elsewhere"
        monkeypatch.setenv("JARVIS_DATA_DIR", str(elsewhere))
        get_settings.cache_clear()
        assert default_database().path == elsewhere / "jarvis.db"
