"""
Persistent store (issue #20): the SQLite migration runner, the DB-backed device
credential store, and the phone-session repository.

Seams under test (pre-agreed in the ticket): the migration runner, the
credential store, the session repository against a tmp-path database. Tests
observe the store through its public API; where the assertion is about the file
itself ("tokens are never stored in plaintext") they read the raw bytes.
"""

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import hashlib
import sqlite3

import pytest

from jarvis.config import get_settings
from jarvis.storage import (
    Database,
    DeviceCredentialRepository,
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


def _store_bytes(data_dir: Path) -> bytes:
    """Everything the store has on disk: the database file and any journal
    or WAL beside it."""
    return b"".join(p.read_bytes() for p in sorted(data_dir.glob("jarvis.db*")))


class TestDeviceCredentialStore:
    def test_database_file_holds_the_hash_and_no_plaintext(self, data_dir):
        """Read the file, not the API: the token must exist nowhere on disk in
        a form that could be replayed."""
        from jarvis.devices import device_credentials as dc
        token = dc.enroll("a1b2c3", "LAPTOP-DB")

        raw = _store_bytes(data_dir)

        assert token.encode() not in raw
        # Not vacuous: what IS stored is the token's SHA-256, computed here
        # independently of the store.
        assert hashlib.sha256(token.encode()).hexdigest().encode() in raw
        # One store, not two: nothing writes the pre-SQLite JSON any more.
        assert not (data_dir / "device_credentials.json").exists()

    def test_touch_refreshes_the_device_metadata(self, tmp_path):
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        store.enroll("b2c3d4", "OLD-NAME")
        enrolled_at = store.list_devices()[0]["last_seen"]

        store.touch("b2c3d4", "NEW-NAME")

        [device] = store.list_devices()
        assert device["hostname"] == "NEW-NAME"
        assert device["last_seen"] >= enrolled_at

    def test_touching_an_unknown_device_does_not_enrol_it(self, tmp_path):
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))

        store.touch("b2c3d4", "GHOST")

        assert not store.known("b2c3d4")
        assert store.list_devices() == []

    def test_lists_devices_by_id_without_hashes(self, tmp_path):
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        store.enroll("zz0002", "LAPTOP-Z")
        store.enroll("aa0001", "LAPTOP-A")

        devices = store.list_devices()

        assert [d["device_id"] for d in devices] == ["AA0001", "ZZ0002"]
        assert set(devices[0]) == {"device_id", "hostname", "first_seen", "last_seen"}

    def test_enrolling_a_known_device_keeps_first_seen_and_replaces_the_token(
        self, tmp_path
    ):
        """Characterisation of the semantics carried over from the JSON store
        (#20 keeps them; the pairing handshake reworks enrolment separately)."""
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        first = store.enroll("c3d4e5", "LAPTOP")
        first_seen = store.list_devices()[0]["first_seen"]

        second = store.enroll("c3d4e5", "LAPTOP")

        assert store.verify("C3D4E5", second)
        assert not store.verify("C3D4E5", first)
        assert store.list_devices()[0]["first_seen"] == first_seen
