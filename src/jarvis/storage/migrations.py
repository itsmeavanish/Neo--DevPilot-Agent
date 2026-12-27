"""
Ordered, idempotent schema migrations for the persistent store.

The runner owns one bookkeeping table, ``schema_migrations`` (version, name,
applied_at). Each numbered `Migration` runs inside its own transaction: its
statements, its optional data step and its record are committed together, so
a migration that fails leaves nothing behind and the migrations before it stay
applied. Running again applies only what is still missing — re-running against
a fully migrated database does nothing.

A migration may carry two kinds of Python step besides its SQL:

- `data(conn, data_dir)`: runs inside the transaction, after the statements —
  for backfills and one-time imports of files that live beside the database.
  A raise rolls the whole migration back.
- `after_commit(data_dir)`: housekeeping that must not run unless the
  migration is durably committed (moving an imported file aside). Its failure
  is logged, never fatal.

The bookkeeping table is created by the runner itself (idempotently, before the
first migration is read), because no migration could record its own creation.
Numbered migrations therefore start at 1.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from jarvis.core.logging import get_logger
from jarvis.storage.columns import encode_timestamp, utcnow

logger = get_logger("jarvis.storage.migrations")

HISTORY_TABLE = "schema_migrations"

_CREATE_HISTORY = f"""
CREATE TABLE IF NOT EXISTS {HISTORY_TABLE} (
    version    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    applied_at TEXT NOT NULL
)
"""

#: The pre-SQLite credential store (Phase 0), read once by migration 1.
LEGACY_DEVICE_CREDENTIALS_FILE = "device_credentials.json"

__all__ = ["Migration", "MigrationError", "MIGRATIONS", "run_migrations"]


class MigrationError(RuntimeError):
    """A migration could not be applied, or the recorded history is inconsistent."""


@dataclass(frozen=True)
class Migration:
    """One numbered schema step.

    `statements` run in order inside the migration's transaction, then
    `data`, then the row that records the migration.
    """
    version: int
    name: str
    statements: tuple[str, ...] = ()
    data: Callable[[sqlite3.Connection, Path], None] | None = None
    after_commit: Callable[[Path], None] | None = None


def _import_legacy_device_credentials(conn: sqlite3.Connection, data_dir: Path) -> None:
    """
    One-time import of the JSON credential store that preceded the database.

    Because it runs inside migration 1, it happens exactly once per database:
    the recorded migration is what stops a second start from reading the file
    again. An unreadable file fails the migration rather than importing "no
    devices", which would silently re-open enrolment for every laptop.
    """
    legacy = data_dir / LEGACY_DEVICE_CREDENTIALS_FILE
    if not legacy.is_file():
        return
    rows = _parse_legacy_store(legacy)
    conn.executemany(
        """
        INSERT INTO device_credentials (device_id, token_hash, hostname, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?)
        """,
        rows,
    )
    logger.info("Imported %d device credential(s) from %s", len(rows), legacy)


def _parse_legacy_store(legacy: Path) -> list[tuple[str, str, str, str, str]]:
    """The legacy JSON as table rows: (device_id, token_hash, hostname, first_seen, last_seen).

    Only `token_hash` is required — without it an entry can never verify.
    Metadata that is missing gets the same defaults a fresh enrolment would.
    """
    try:
        raw = json.loads(legacy.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise MigrationError(
            f"{legacy} could not be read ({e}). Fix or remove the file, then start again."
        ) from e
    if not isinstance(raw, dict):
        raise MigrationError(
            f"{legacy} is not a device-credential store (expected a JSON object). "
            "Fix or remove the file, then start again."
        )
    now = encode_timestamp(utcnow())
    rows: list[tuple[str, str, str, str, str]] = []
    for device_id, entry in raw.items():
        token_hash = entry.get("token_hash") if isinstance(entry, dict) else None
        if not isinstance(token_hash, str) or not token_hash:
            raise MigrationError(
                f"{legacy}: entry {device_id!r} has no token_hash. Fix or remove "
                "the entry, then start again."
            )
        rows.append(
            (
                device_id.upper(),
                token_hash,
                str(entry.get("hostname") or "unknown"),
                str(entry.get("first_seen") or now),
                str(entry.get("last_seen") or now),
            )
        )
    return rows


def _retire_legacy_device_credentials(data_dir: Path) -> None:
    """
    Move the imported file aside once its rows are committed. Left in place it
    would pass for the live store, and a database that is later deleted would
    import it again — bringing back laptops that were evicted since.
    """
    legacy = data_dir / LEGACY_DEVICE_CREDENTIALS_FILE
    if legacy.is_file():
        legacy.replace(legacy.with_name(LEGACY_DEVICE_CREDENTIALS_FILE + ".imported"))


#: Every migration this build knows, oldest first. Append here — never edit or
#: reorder an entry that has shipped.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        "device_credentials",
        statements=(
            """
            CREATE TABLE device_credentials (
                device_id  TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL,
                hostname   TEXT NOT NULL DEFAULT 'unknown',
                first_seen TEXT NOT NULL,
                last_seen  TEXT NOT NULL
            )
            """,
        ),
        data=_import_legacy_device_credentials,
        after_commit=_retire_legacy_device_credentials,
    ),
    Migration(
        2,
        "phone_sessions",
        statements=(
            """
            CREATE TABLE phone_sessions (
                id           TEXT PRIMARY KEY,
                device_id    TEXT NOT NULL,
                token_hash   TEXT NOT NULL UNIQUE,
                phone_name   TEXT NOT NULL DEFAULT 'unknown',
                created_at   TEXT NOT NULL,
                expires_at   TEXT NOT NULL,
                revoked_at   TEXT,
                last_seen_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX phone_sessions_device_id ON phone_sessions(device_id)",
        ),
    ),
)


def run_migrations(
    conn: sqlite3.Connection, migrations: tuple[Migration, ...], *, data_dir: Path
) -> list[Migration]:
    """
    Bring `conn`'s database up to the latest version in `migrations`.

    `conn` must be in autocommit mode (`isolation_level=None`): the runner
    manages its own transactions. `data_dir` is the directory holding the
    database file, where a data step finds files to import. Returns the
    migrations this call applied.
    """
    conn.execute(_CREATE_HISTORY)
    _check_migration_list(migrations)
    applied = _applied_versions(conn)
    _check_history(applied, migrations)
    ran: list[Migration] = []
    for migration in migrations:
        if migration.version in applied:
            continue
        if not _apply(conn, migration, data_dir):
            continue
        if migration.after_commit is not None:
            _after_commit(migration, data_dir)
        ran.append(migration)
        logger.info("Applied migration %d (%s)", migration.version, migration.name)
    return ran


def _check_migration_list(migrations: tuple[Migration, ...]) -> None:
    versions = [m.version for m in migrations]
    if versions != sorted(set(versions)):
        raise MigrationError(
            f"Migration versions must be strictly increasing, got {versions}"
        )


def _check_history(applied: set[int], migrations: tuple[Migration, ...]) -> None:
    unknown = sorted(applied - {m.version for m in migrations})
    if unknown:
        raise MigrationError(
            f"Database schema is newer than this build: recorded migration(s) "
            f"{unknown} have no migration here, so this build does not know the "
            "shape of the data it would be reading. Deploy a build that matches "
            "the database (or restore a matching backup) instead."
        )
    # Recorded migrations must be a prefix of the list. "2 applied, 1 missing"
    # means the history was tampered with or restored only partly.
    missing: Migration | None = None
    for migration in migrations:
        if migration.version not in applied:
            missing = migration
        elif missing is not None:
            raise MigrationError(
                f"Migration history is inconsistent: {migration.version} "
                f"({migration.name}) is recorded but {missing.version} "
                f"({missing.name}) is not. Restore the database from a backup."
            )


def _applied_versions(conn: sqlite3.Connection) -> set[int]:
    return {row[0] for row in conn.execute(f"SELECT version FROM {HISTORY_TABLE}")}


def _apply(conn: sqlite3.Connection, migration: Migration, data_dir: Path) -> bool:
    """
    Run one migration in its own transaction. Returns False if, by the time the
    write lock was ours, another runner had already committed it.
    """
    # IMMEDIATE takes the write lock up front, so two processes starting on the
    # same fresh file queue behind each other instead of failing mid-transaction.
    conn.execute("BEGIN IMMEDIATE")
    try:
        if migration.version in _applied_versions(conn):
            conn.execute("ROLLBACK")
            return False
        for statement in migration.statements:
            conn.execute(statement)
        if migration.data is not None:
            migration.data(conn, data_dir)
        conn.execute(
            f"INSERT INTO {HISTORY_TABLE} (version, name, applied_at) VALUES (?, ?, ?)",
            (migration.version, migration.name, encode_timestamp(utcnow())),
        )
        conn.execute("COMMIT")
    except BaseException as e:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise MigrationError(
            f"Migration {migration.version} ({migration.name}) failed and was rolled back: {e}"
        ) from e
    return True


def _after_commit(migration: Migration, data_dir: Path) -> None:
    try:
        migration.after_commit(data_dir)  # type: ignore[misc]  # caller checked
    except Exception:
        logger.warning(
            "Post-commit step of migration %d (%s) failed; the migration itself "
            "is committed and will not run again",
            migration.version,
            migration.name,
            exc_info=True,
        )
