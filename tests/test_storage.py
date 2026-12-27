"""
Persistent store (issue #20): the SQLite migration runner, the DB-backed device
credential store, and the phone-session repository.

Seams under test (pre-agreed in the ticket): the migration runner, the
credential store, the session repository against a tmp-path database. Tests
observe the store through its public API; where the assertion is about the file
itself ("tokens are never stored in plaintext") they read the raw bytes.
"""

import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

import pytest

from jarvis.config import get_settings
from jarvis.storage import (
    Database,
    DeviceAlreadyEnrolledError,
    DeviceCredentialRepository,
    Migration,
    MigrationError,
    PhoneSessionRepository,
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

    def test_newer_database_boots_when_everything_this_build_knows_is_there(
        self, tmp_path
    ):
        """Rolling back: an older build starts on a database a newer build
        wrote. That is fine as long as its own migrations are all recorded,
        and it must leave the newer ones untouched so moving forward again
        is a no-op."""
        path = tmp_path / "jarvis.db"
        newer_build = LEDGER_MIGRATIONS + (
            Migration(3, "added_later", statements=("CREATE TABLE later (id INTEGER)",)),
            Migration(4, "added_even_later", statements=()),
        )
        Database(path, migrations=newer_build).migrate()

        applied_by_rolled_back_build = Database(path, migrations=LEDGER_MIGRATIONS).migrate()

        assert applied_by_rolled_back_build == []
        with _open_raw(path) as conn:
            assert _recorded(conn) == {
                1: "create_ledger", 2: "seed_ledger", 3: "added_later", 4: "added_even_later",
            }
        # Forward again: the newer build finds its work already done.
        assert Database(path, migrations=newer_build).migrate() == []

    def test_newer_database_that_is_also_missing_something_is_rejected(self, tmp_path):
        """Behind and ahead at once is neither a clean rollback nor a clean
        upgrade — the histories do not line up."""
        path = tmp_path / "jarvis.db"
        Database(path, migrations=LEDGER_MIGRATIONS).migrate()
        with _open_raw(path) as conn:
            conn.execute("DELETE FROM schema_migrations WHERE version = 2")
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) "
                "VALUES (9, 'from_a_newer_build', 'x')"
            )
            conn.commit()

        with pytest.raises(MigrationError, match="9"):
            Database(path, migrations=LEDGER_MIGRATIONS).migrate()

    def test_unknown_migration_below_the_newest_known_is_rejected(self, tmp_path):
        """An unknown version sitting under one this build knows means two
        builds numbered their migrations differently — not a rollback. Nothing
        of this build is missing here; only the ordering is wrong."""
        path = tmp_path / "jarvis.db"
        other_numbering = LEDGER_MIGRATIONS + (Migration(3, "third", statements=()),)
        Database(path, migrations=other_numbering).migrate()  # records 1, 2 and 3
        this_build = (LEDGER_MIGRATIONS[0], other_numbering[2])  # knows 1 and 3, not 2

        with pytest.raises(MigrationError, match="differently"):
            Database(path, migrations=this_build).migrate()

    def test_a_version_recorded_under_another_name_is_rejected(self, tmp_path):
        """A migration's name is part of its identity. The same number with a
        different name means a shipped migration was edited."""
        path = tmp_path / "jarvis.db"
        Database(path, migrations=LEDGER_MIGRATIONS).migrate()
        with _open_raw(path) as conn:
            conn.execute("UPDATE schema_migrations SET name = 'quietly_rewritten' WHERE version = 2")
            conn.commit()

        with pytest.raises(MigrationError, match="seed_ledger"):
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

    def test_work_committed_by_another_runner_meanwhile_is_not_repeated(self, tmp_path):
        """Two processes can start on the same fresh file. Whatever the first
        one commits after the second read the history must not be applied a
        second time (or fail on a duplicate record)."""
        def other_runner_commits_version_2(conn, data_dir):
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) "
                "VALUES (2, 'seed_ledger', 'elsewhere')"
            )

        racing = (
            Migration(
                1,
                "create_ledger",
                statements=("CREATE TABLE ledger (id INTEGER PRIMARY KEY, note TEXT NOT NULL)",),
                data=other_runner_commits_version_2,
            ),
            LEDGER_MIGRATIONS[1],
        )

        applied = Database(tmp_path / "jarvis.db", migrations=racing).migrate()

        assert [m.version for m in applied] == [1]
        with _open_raw(tmp_path / "jarvis.db") as conn:
            assert _ledger(conn) == []  # not seeded by this runner
            assert _recorded(conn) == {1: "create_ledger", 2: "seed_ledger"}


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
    def test_enrolling_writes_no_json_copy_beside_the_database(self, data_dir):
        """One store, not two: nothing writes the pre-SQLite JSON any more, so
        no file can disagree with the database. (The never-plaintext guarantee
        itself is tested against the raw file in test_pairing_security.py.)"""
        from jarvis.devices import device_credentials as dc

        dc.enroll("a1b2c3", "LAPTOP-DB")

        assert (data_dir / "jarvis.db").is_file()
        assert not (data_dir / "device_credentials.json").exists()

    def test_device_ids_are_keyed_exactly_as_the_agent_registry_keys_them(self, tmp_path):
        """One rule for a Device id — the registry's — wherever it is the key.
        Otherwise a session or credential could fail to match the laptop it
        is for by a stray space."""
        from jarvis.devices.agent_registry import normalize_agent_device_id

        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        token = store.enroll("  ab12cd\n", "LAPTOP")

        assert normalize_agent_device_id(" ab12cd ") == "AB12CD"
        assert [d["device_id"] for d in store.list_devices()] == ["AB12CD"]
        assert store.known(" AB12CD ")
        assert store.verify("ab12Cd", token)
        store.touch(" ab12cd ", "LAPTOP-2")
        assert store.remove("ab12CD")
        assert not store.known("AB12CD")

    @pytest.mark.parametrize("no_device", ["", "   ", None])
    def test_a_device_with_no_id_cannot_enroll(self, tmp_path, no_device):
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))

        with pytest.raises(ValueError, match="device_id"):
            store.enroll(no_device, "LAPTOP")
        assert store.list_devices() == []

    def test_touch_refreshes_the_device_metadata(self, tmp_path):
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        store.enroll("b2c3d4", "OLD-NAME")
        enrolled_at = datetime.fromisoformat(store.list_devices()[0]["last_seen"])
        later = enrolled_at + timedelta(minutes=5)

        store.touch("b2c3d4", "NEW-NAME", now=later)

        [device] = store.list_devices()
        assert device["hostname"] == "NEW-NAME"
        # Strictly advanced — to the injected instant, not merely "not earlier".
        assert datetime.fromisoformat(device["last_seen"]) == later

    def test_a_hostname_that_is_not_text_is_coerced_not_rejected(self, tmp_path):
        """`hostname` arrives in a registration message. Whatever shape it
        comes in, the store accepts it — as text."""
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))

        store.enroll("e5f6a7", 12345)
        store.touch("E5F6A7", ["not", "a", "string"])
        store.touch("E5F6A7", None)  # no hostname given: leave it alone
        store.enroll("0a1b2c", None)

        hostnames = {d["device_id"]: d["hostname"] for d in store.list_devices()}
        assert hostnames == {"E5F6A7": "['not', 'a', 'string']", "0A1B2C": "unknown"}

    def test_verify_refuses_anything_that_is_not_a_non_empty_string(self, tmp_path):
        """The token arrives in a registration message from the network. A
        number or an object is not a match — not a crash in the handler."""
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        store.enroll("d4e5f6", "LAPTOP")

        assert not store.verify("D4E5F6", None)
        assert not store.verify("D4E5F6", 12345)
        assert not store.verify("D4E5F6", {"device_token": "x"})

    def test_verify_compares_in_constant_time_known_device_or_not(self, tmp_path, monkeypatch):
        """Timing cannot be observed in a test; the shape that produces it
        can. An unknown device must go through the same single comparison as a
        wrong token — against a stand-in hash — so the two cannot be told
        apart by how long they take."""
        real_compare = secrets.compare_digest
        comparisons = []

        def counting_compare(presented, stored):
            comparisons.append((presented, stored))
            return real_compare(presented, stored)

        monkeypatch.setattr(secrets, "compare_digest", counting_compare)
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        token = store.enroll("d4e5f6", "LAPTOP")

        assert store.verify("D4E5F6", token) is True
        assert store.verify("D4E5F6", _one_char_changed(token)) is False
        assert store.verify("UNKNOWN", token) is False

        assert len(comparisons) == 3
        assert all(len(presented) == len(stored) == 64 for presented, stored in comparisons)

    def test_touching_an_unknown_device_does_not_enroll_it(self, tmp_path):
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

    def test_enrolling_a_known_device_is_refused_and_keeps_its_token(self, tmp_path):
        """Enrollment happens once per device. It must never be the side
        effect of a call: to re-enroll, evict the device explicitly first."""
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        first = store.enroll("c3d4e5", "LAPTOP")
        enrolled = store.list_devices()[0]

        with pytest.raises(DeviceAlreadyEnrolledError, match="C3D4E5"):
            store.enroll("c3d4e5", "IMPOSTOR")

        assert store.verify("C3D4E5", first)
        assert store.list_devices() == [enrolled]  # hostname, first_seen: untouched


def _sha(token: str) -> str:
    """The store's on-disk form of a token, computed independently of it."""
    return hashlib.sha256(token.encode()).hexdigest()


def _instant(stamp: str) -> datetime:
    """What `list_devices()` reports as a timestamp, as a datetime."""
    return datetime.fromisoformat(stamp)


def _legacy_entry(token: str, hostname: str, first_seen: str, last_seen: str) -> dict:
    return {
        "token_hash": _sha(token),
        "hostname": hostname,
        "first_seen": first_seen,
        "last_seen": last_seen,
    }


class TestLegacyCredentialImport:
    """A pre-SQLite deployment keeps its enrolled laptops across the upgrade."""

    def test_existing_json_store_is_imported_exactly_once(self, tmp_path):
        legacy = tmp_path / "device_credentials.json"
        old_token = "legacy-device-token"
        legacy.write_text(
            json.dumps(
                {
                    "ABC123": _legacy_entry(old_token, "OLD-LAPTOP", "2026-07-01T10:00:00+00:00", "2026-07-02T11:30:00+00:00"),
                    "DEF456": _legacy_entry("other-token", "SECOND", "2026-07-03T00:00:00+00:00", "2026-07-03T00:00:00+00:00"),
                }
            ),
            encoding="utf-8",
        )
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))

        # First start after the upgrade: the devices carry over, hashes intact.
        assert store.known("abc123")
        assert store.verify("ABC123", old_token)
        assert not store.verify("ABC123", "wrong-token")
        devices = {d["device_id"]: d for d in store.list_devices()}
        assert set(devices) == {"ABC123", "DEF456"}
        assert devices["ABC123"]["hostname"] == "OLD-LAPTOP"
        assert _instant(devices["ABC123"]["first_seen"]) == datetime(2026, 7, 1, 10, tzinfo=timezone.utc)
        assert _instant(devices["ABC123"]["last_seen"]) == datetime(2026, 7, 2, 11, 30, tzinfo=timezone.utc)
        assert _instant(devices["DEF456"]["first_seen"]) == datetime(2026, 7, 3, tzinfo=timezone.utc)

        # Later starts never read the file again: an eviction stands, and a
        # device written to the file afterwards does not appear.
        assert store.remove("ABC123")
        legacy.write_text(
            json.dumps(
                {
                    "ABC123": _legacy_entry("old_token", "OLD-LAPTOP", "2026-07-01T10:00:00+00:00", "x"),
                    "ZZZ999": _legacy_entry("late", "LATE", "x", "x"),
                }
            ),
            encoding="utf-8",
        )
        restarted = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))
        assert not restarted.known("ABC123")
        assert not restarted.known("ZZZ999")
        assert restarted.verify("DEF456", "other-token")

    def test_entry_with_only_a_hash_imports_with_defaults(self, tmp_path):
        (tmp_path / "device_credentials.json").write_text(
            json.dumps({"ABC123": {"token_hash": _sha("bare")}}), encoding="utf-8"
        )
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))

        assert store.verify("ABC123", "bare")
        [device] = store.list_devices()
        assert device["hostname"] == "unknown"
        assert device["first_seen"] == device["last_seen"]  # stamped at import

    def test_malformed_metadata_is_parsed_or_defaulted_never_copied(self, tmp_path):
        """The old file was free-form JSON. A timestamp is kept only if it is
        one (and then as UTC); anything else becomes the import time. A
        hostname of any shape becomes text."""
        (tmp_path / "device_credentials.json").write_text(
            json.dumps(
                {
                    "ABC123": {
                        "token_hash": _sha("kept"),
                        "hostname": 12345,
                        "first_seen": "yesterday",
                        "last_seen": "2026-07-02T11:30:00+05:30",  # real, but not UTC
                    }
                }
            ),
            encoding="utf-8",
        )
        store = DeviceCredentialRepository(Database(tmp_path / "jarvis.db"))

        assert store.verify("ABC123", "kept")
        [device] = store.list_devices()
        assert device["hostname"] == "12345"
        assert _instant(device["last_seen"]) == datetime(2026, 7, 2, 6, 0, tzinfo=timezone.utc)
        first_seen = _instant(device["first_seen"])
        assert first_seen.utcoffset() == timedelta(0)
        assert abs(first_seen - datetime.now(timezone.utc)) < timedelta(minutes=1)

    @pytest.mark.parametrize(
        "broken",
        [
            "{not json",
            json.dumps(["ABC123"]),
            json.dumps({"ABC123": "not-an-entry"}),
            json.dumps({"ABC123": {"hostname": "no-hash"}}),
            json.dumps({"ABC123": {"token_hash": ""}}),
        ],
    )
    def test_unreadable_legacy_store_fails_the_migration_loudly(self, tmp_path, broken):
        """The JSON store used to treat a corrupt file as 'no known devices',
        which re-opened enrollment for every laptop. A one-time import must
        not do that: refuse to start until the file is fixed or removed."""
        legacy = tmp_path / "device_credentials.json"
        legacy.write_text(broken, encoding="utf-8")

        with pytest.raises(MigrationError, match="device_credentials.json"):
            Database(tmp_path / "jarvis.db").migrate()

        # Nothing was recorded, so a fixed file is imported on the next start.
        with _open_raw(tmp_path / "jarvis.db") as conn:
            assert _recorded(conn) == {}
        legacy.write_text(json.dumps({"ABC123": _legacy_entry("fixed", "F", "a", "b")}), encoding="utf-8")
        assert DeviceCredentialRepository(Database(tmp_path / "jarvis.db")).verify("ABC123", "fixed")

    def test_imported_file_is_moved_aside_once_it_is_in_the_database(self, tmp_path):
        """Left in place, the stale file would look like the live store — and a
        deleted database would re-import it, resurrecting evicted laptops."""
        legacy = tmp_path / "device_credentials.json"
        original = json.dumps({"ABC123": _legacy_entry("kept", "K", "a", "b")})
        legacy.write_text(original, encoding="utf-8")

        Database(tmp_path / "jarvis.db").migrate()

        assert not legacy.exists()
        assert (tmp_path / "device_credentials.json.imported").read_text(encoding="utf-8") == original


TEN_MINUTES = timedelta(minutes=10)


def _one_char_changed(token: str) -> str:
    """The token with one character changed: the smallest possible mistake."""
    last = token[-1]
    return token[:-1] + ("A" if last != "A" else "B")


class TestPhoneSessions:
    """The repository behind Phone sessions (pairing handshake #27, route
    authorization #28). Built here; wired there."""

    @pytest.fixture()
    def sessions(self, tmp_path) -> PhoneSessionRepository:
        return PhoneSessionRepository(Database(tmp_path / "jarvis.db"))

    def test_create_lookup_list_revoke_lookup(self, sessions):
        """The acceptance flow from the ticket, end to end."""
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)

        found = sessions.lookup(issued.token)
        assert found is not None
        assert found.id == issued.session.id
        assert found.device_id == "AB12CD"

        assert [s.id for s in sessions.list_for_device("ab12cd")] == [issued.session.id]

        assert sessions.revoke(issued.session.id) is True

        assert sessions.lookup(issued.token) is None

    def test_lookup_needs_the_exact_token(self, sessions):
        """A session token is `<session id>.<secret>`. Neither half alone, nor
        the token with one character changed, nor anything not shaped like a
        token, is ever a session — and nothing of the kind raises."""
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)
        session_id, secret = issued.token.split(".", 1)

        assert sessions.lookup(issued.token) is not None
        for not_the_token in (
            _one_char_changed(issued.token),
            ("A" if session_id[0] != "A" else "B") + issued.token[1:],  # other session id
            session_id,
            secret,
            "",
            None,
            12345,
            ".",
            ".secret",
            "id.",
        ):
            assert sessions.lookup(not_the_token) is None

    def test_a_session_belongs_to_exactly_one_device(self, sessions):
        one = sessions.create("ab12cd", ttl=TEN_MINUTES)
        two = sessions.create("ef34gh", ttl=TEN_MINUTES)

        assert sessions.lookup(one.token).device_id == "AB12CD"
        assert sessions.lookup(two.token).device_id == "EF34GH"
        assert [s.device_id for s in sessions.list_for_device("AB12CD")] == ["AB12CD"]
        assert sessions.list_for_device("ZZZZZZ") == []

    def test_revoking_twice_reports_nothing_left_to_revoke(self, sessions):
        created = sessions.create("ab12cd", ttl=TEN_MINUTES).session

        assert sessions.revoke(created.id) is True
        assert sessions.revoke(created.id) is False
        assert sessions.revoke("no-such-session") is False

    def test_revoked_sessions_stay_listed_with_the_revocation_time(self, sessions):
        created = sessions.create("ab12cd", ttl=TEN_MINUTES).session
        revoked_at = created.created_at + timedelta(minutes=1)

        sessions.revoke(created.id, now=revoked_at)

        [session] = sessions.list_for_device("AB12CD")
        assert session.revoked_at == revoked_at
        assert session.created_at == created.created_at

    def test_expired_sessions_are_invalid(self, sessions):
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)
        expires_at = issued.session.expires_at

        # Live right up to the last microsecond, dead at the instant of expiry.
        just_before = expires_at - timedelta(microseconds=1)
        assert sessions.lookup(issued.token, now=just_before) is not None
        assert sessions.lookup(issued.token, now=expires_at) is None
        assert sessions.lookup(issued.token, now=expires_at + TEN_MINUTES) is None

    def test_database_file_holds_no_plaintext_token(self, tmp_path, sessions):
        """Read the file, not the API: neither the token nor the secret inside
        it may exist anywhere on disk in a form that could be replayed."""
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)
        secret = issued.token.split(".", 1)[1]

        raw = _store_bytes(tmp_path)

        assert issued.token.encode() not in raw
        assert secret.encode() not in raw
        # And what was written is reachable only through the real token.
        assert sessions.lookup(issued.token) is not None
        assert sessions.lookup(_one_char_changed(issued.token)) is None

    def test_a_caller_may_supply_the_token_and_it_is_stored_the_same_way(self, tmp_path, sessions):
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES, token="chosen-id.S3CRET-value")

        assert issued.token == "chosen-id.S3CRET-value"
        assert issued.session.id == "chosen-id"
        assert sessions.lookup("chosen-id.S3CRET-value") is not None
        assert b"S3CRET-value" not in _store_bytes(tmp_path)

    def test_records_never_carry_the_secret_or_its_hash(self, sessions):
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)

        for record in [sessions.lookup(issued.token), *sessions.list_for_device("AB12CD"), issued.session]:
            assert not hasattr(record, "token")
            assert not hasattr(record, "token_hash")
            assert not hasattr(record, "secret")

    def test_expire_removes_sessions_past_their_expiry(self, sessions):
        t0 = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        expired = sessions.create("ab12cd", ttl=TEN_MINUTES, now=t0).session
        stale = sessions.create("ab12cd", ttl=timedelta(days=1), now=t0).session
        sessions.revoke(stale.id, now=t0 + timedelta(minutes=1))
        fresh = sessions.create("ab12cd", ttl=timedelta(days=1), now=t0 + timedelta(minutes=5)).session

        assert sessions.expire(now=expired.expires_at + timedelta(seconds=1)) == 1

        # Removed outright — history and all — and only those past expiry: the
        # revoked session (not yet expired) and the fresh one are untouched.
        assert [s.id for s in sessions.list_for_device("AB12CD")] == [stale.id, fresh.id]

    def test_expire_with_nothing_to_do_removes_nothing(self, sessions):
        sessions.create("ab12cd", ttl=TEN_MINUTES)

        assert sessions.expire() == 0
        assert len(sessions.list_for_device("AB12CD")) == 1

    def test_touch_records_when_a_session_was_last_used(self, sessions):
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)
        used_at = issued.session.created_at + timedelta(minutes=2)

        assert sessions.touch(issued.session.id, now=used_at) is True

        assert sessions.lookup(issued.token).last_seen_at == used_at
        # Nothing to record for a session that is not live.
        assert sessions.touch("no-such-session", now=used_at) is False
        sessions.revoke(issued.session.id)
        assert sessions.touch(issued.session.id, now=used_at) is False

    def test_a_session_that_would_be_dead_on_arrival_is_rejected(self, sessions):
        with pytest.raises(ValueError, match="ttl"):
            sessions.create("ab12cd", ttl=timedelta(0))
        with pytest.raises(ValueError, match="ttl"):
            sessions.create("ab12cd", ttl=-TEN_MINUTES)

    @pytest.mark.parametrize("no_device", ["", "   ", None])
    def test_a_session_cannot_be_bound_to_no_device(self, sessions, no_device):
        with pytest.raises(ValueError, match="device_id"):
            sessions.create(no_device, ttl=TEN_MINUTES)

    @pytest.mark.parametrize("not_a_token", ["", ".", "no-separator", ".secret", "id.", 12345])
    def test_a_supplied_token_must_be_shaped_like_one(self, sessions, not_a_token):
        """The id before the dot is what lookup() will fetch the row by, so a
        token without both halves could never be found again."""
        with pytest.raises(ValueError, match="token"):
            sessions.create("ab12cd", ttl=TEN_MINUTES, token=not_a_token)

    def test_sessions_survive_a_restart(self, tmp_path, sessions):
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)

        restarted = PhoneSessionRepository(Database(tmp_path / "jarvis.db"))

        assert restarted.lookup(issued.token).id == issued.session.id

    def test_every_lookup_makes_exactly_one_equal_length_constant_time_comparison(
        self, sessions, monkeypatch
    ):
        """Timing cannot be observed in a test; the shape that produces it
        can. A wrong secret, an unknown session id and a token not even shaped
        like one must each go through the same single comparison as the right
        token — against a stand-in hash where there is no row — so none of
        them can be told apart by how long they take."""
        real_compare = secrets.compare_digest
        comparisons = []

        def counting_compare(presented, stored):
            comparisons.append((presented, stored))
            return real_compare(presented, stored)

        monkeypatch.setattr(secrets, "compare_digest", counting_compare)
        issued = sessions.create("ab12cd", ttl=TEN_MINUTES)
        comparisons.clear()  # only lookups are under test

        sessions.lookup(issued.token)                     # the right token
        sessions.lookup(_one_char_changed(issued.token))  # wrong secret
        sessions.lookup("no-such-id.some-secret")         # unknown session id
        sessions.lookup("not-shaped-like-a-token")        # not a token at all

        assert len(comparisons) == 4
        assert all(len(presented) == len(stored) == 64 for presented, stored in comparisons)


class TestStartup:
    def test_starting_the_app_migrates_the_store(self, data_dir, monkeypatch):
        """Migrations — and the one-time legacy import — run when the server
        starts, so a broken one fails the deploy instead of the first laptop
        that happens to connect."""
        # Startup also persists the LLM provider under ~/.jarvis; keep that
        # write off the machine running the tests.
        monkeypatch.setattr(
            "jarvis.runtime_llm._CONFIG_PATH", data_dir / "runtime" / "llm_runtime.json"
        )
        legacy = data_dir / "device_credentials.json"
        legacy.write_text(
            json.dumps({"ABC123": _legacy_entry("carried-over", "OLD-LAPTOP", "a", "b")}),
            encoding="utf-8",
        )

        from fastapi.testclient import TestClient

        from jarvis.main import app
        with TestClient(app):
            pass

        assert (data_dir / "jarvis.db").is_file()
        from jarvis.devices import device_credentials as dc
        assert dc.verify("ABC123", "carried-over")
