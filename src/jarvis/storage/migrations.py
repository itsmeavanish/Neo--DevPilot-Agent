"""
Ordered, idempotent schema migrations for the persistent store.

The runner owns one bookkeeping table, ``schema_migrations`` (version, name,
applied_at). Each numbered `Migration` runs inside its own transaction:
its statements and its record are committed together, so a migration that
fails leaves nothing behind and the migrations before it stay applied. Running
again applies only what is still missing — re-running against a fully migrated
database does nothing.

The bookkeeping table is created by the runner itself (idempotently, before the
first migration is read), because no migration could record its own creation.
Numbered migrations therefore start at 1.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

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

__all__ = ["Migration", "MigrationError", "MIGRATIONS", "run_migrations"]


class MigrationError(RuntimeError):
    """A migration could not be applied, or the recorded history is inconsistent."""


@dataclass(frozen=True)
class Migration:
    """One numbered schema step. `statements` run in order inside the migration's
    transaction, alongside the row that records it."""
    version: int
    name: str
    statements: tuple[str, ...] = ()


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
    ),
)


def run_migrations(conn: sqlite3.Connection, migrations: tuple[Migration, ...]) -> list[Migration]:
    """
    Bring `conn`'s database up to the latest version in `migrations`.

    `conn` must be in autocommit mode (`isolation_level=None`): the runner
    manages its own transactions. Returns the migrations this call applied.
    """
    conn.execute(_CREATE_HISTORY)
    _check_migration_list(migrations)
    applied = _applied_versions(conn)
    _check_history(applied, migrations)
    ran: list[Migration] = []
    for migration in migrations:
        if migration.version in applied:
            continue
        _apply(conn, migration)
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


def _apply(conn: sqlite3.Connection, migration: Migration) -> None:
    # IMMEDIATE takes the write lock up front, so two processes starting on the
    # same fresh file queue behind each other instead of failing mid-transaction.
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in migration.statements:
            conn.execute(statement)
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
