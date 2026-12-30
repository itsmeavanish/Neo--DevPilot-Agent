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

History and rollback
--------------------
A migration's (version, name) pair is its identity. The history records both,
and a version recorded under another name is refused: it means a shipped
migration was edited after databases were written with it.

An **older build on a newer database** — a rollback — is allowed to boot when

- every migration the build knows is recorded under the name it knows, and
- every migration it does *not* know is newer than the newest one it knows.

The older build never touches those newer records, so moving forward again
finds its work done. It refuses instead when the database is ahead *and*
behind at once (neither a rollback nor an upgrade), or when an unknown
migration sits below a known one (two builds numbered their migrations
differently). The runner cannot see what a newer migration *did*: a rollback
is only safe across migrations that add. One that renamed or dropped something
this build uses fails when it is used, not here — so keep migrations that a
rollback may cross additive, and do destructive changes in a later migration
than the one that stops using the old shape.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from jarvis.core.identifiers import normalize_device_id
from jarvis.core.logging import get_logger
from jarvis.storage.columns import as_hostname, as_utc, encode_timestamp, utcnow
from jarvis.storage.transactions import write_transaction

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
    devices", which would silently re-open enrollment for every laptop.
    """
    legacy = data_dir / LEGACY_DEVICE_CREDENTIALS_FILE
    if not legacy.is_file():
        return
    rows = _parse_legacy_store(legacy, now=utcnow())
    conn.executemany(
        """
        INSERT INTO device_credentials (device_id, token_hash, hostname, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?)
        """,
        rows,
    )
    logger.info("Imported %d device credential(s) from %s", len(rows), legacy)


def _parse_legacy_store(legacy: Path, *, now: datetime) -> list[tuple[str, str, str, str, str]]:
    """
    The legacy JSON as table rows:
    ``(device_id, token_hash, hostname, first_seen, last_seen)``.

    `token_hash` is the one field an entry cannot do without — without it the
    device could never verify. Everything else is parsed rather than trusted:
    a timestamp counts only if it is one (kept as UTC), a hostname of any shape
    becomes text, and whatever is missing gets what a fresh enrollment would.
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
                normalize_device_id(device_id),
                token_hash,
                as_hostname(entry.get("hostname")),
                encode_timestamp(_legacy_instant(entry.get("first_seen"), now)),
                encode_timestamp(_legacy_instant(entry.get("last_seen"), now)),
            )
        )
    return rows


def _legacy_instant(value: object, default: datetime) -> datetime:
    """A legacy timestamp as a timezone-aware UTC datetime — `default` unless it parses."""
    if isinstance(value, str):
        try:
            return as_utc(datetime.fromisoformat(value))
        except ValueError:
            pass
    return default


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
    Migration(
        3,
        "coding_runs",
        statements=(
            """
            CREATE TABLE runs (
                id            TEXT PRIMARY KEY,
                device_id     TEXT NOT NULL,
                workspace     TEXT NOT NULL,
                intent        TEXT NOT NULL,
                agent_path    TEXT NOT NULL,
                base_revision TEXT,
                provider      TEXT,
                model         TEXT,
                status        TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL,
                finished_at   TEXT
            )
            """,
            "CREATE INDEX runs_device_created ON runs(device_id, created_at DESC, id DESC)",
            "CREATE INDEX runs_workspace_created ON runs(workspace, created_at DESC, id DESC)",
            "CREATE INDEX runs_updated ON runs(updated_at)",
            """
            CREATE TABLE run_events (
                run_id     TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                seq        INTEGER NOT NULL,
                type       TEXT NOT NULL,
                payload    TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (run_id, seq)
            )
            """,
            """
            CREATE TABLE run_approvals (
                id            TEXT PRIMARY KEY,
                run_id        TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                base_revision TEXT NOT NULL,
                patch_hash    TEXT NOT NULL,
                decision      TEXT NOT NULL,
                decided_by    TEXT NOT NULL,
                decided_at    TEXT NOT NULL
            )
            """,
            "CREATE INDEX run_approvals_run ON run_approvals(run_id, decided_at)",
            """
            CREATE TABLE run_receipts (
                id           TEXT PRIMARY KEY,
                run_id       TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                command      TEXT NOT NULL,
                cwd          TEXT,
                exit_code    INTEGER,
                duration_ms  INTEGER NOT NULL,
                recorded_at  TEXT NOT NULL
            )
            """,
            "CREATE INDEX run_receipts_run ON run_receipts(run_id, recorded_at)",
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
    applied = _applied_migrations(conn)
    _check_history(applied, migrations)
    ran: list[Migration] = []
    for migration in migrations:
        if migration.version in applied:
            continue
        if not _apply(conn, migration, data_dir):
            continue
        if migration.after_commit is not None:
            _after_commit(migration.after_commit, migration, data_dir)
        ran.append(migration)
        logger.info("Applied migration %d (%s)", migration.version, migration.name)
    return ran


def _check_migration_list(migrations: tuple[Migration, ...]) -> None:
    versions = [m.version for m in migrations]
    if versions != sorted(set(versions)):
        raise MigrationError(
            f"Migration versions must be strictly increasing, got {versions}"
        )


def _check_history(applied: dict[int, str], migrations: tuple[Migration, ...]) -> None:
    known = {m.version: m.name for m in migrations}

    renamed = [
        f"{version} (recorded as {applied[version]!r}, called {known[version]!r} here)"
        for version in sorted(applied)
        if version in known and applied[version] != known[version]
    ]
    if renamed:
        raise MigrationError(
            "A shipped migration has been changed: " + "; ".join(renamed) + ". "
            "A migration's name is part of its identity — add a new migration rather "
            "than editing one, or restore a database this build wrote."
        )

    newer = sorted(version for version in applied if version not in known)
    if newer:
        _check_rollback(applied, known, migrations, newer)
        return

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


def _check_rollback(
    applied: dict[int, str],
    known: dict[int, str],
    migrations: tuple[Migration, ...],
    newer: list[int],
) -> None:
    """The database is ahead of this build. Allowed only as a clean rollback."""
    missing = [m for m in migrations if m.version not in applied]
    if missing:
        raise MigrationError(
            f"The database is ahead of this build (it has {newer}) and behind it at "
            f"the same time (it lacks {[m.version for m in missing]}): neither a "
            "rollback nor an upgrade. Restore a backup that matches this build."
        )
    interleaved = [version for version in newer if version < max(known, default=0)]
    if interleaved:
        raise MigrationError(
            f"The database has migration(s) {interleaved} that this build does not "
            "know, below ones it does: two builds numbered their migrations "
            "differently. Restore a backup that matches this build."
        )
    logger.warning(
        "Database is ahead of this build: it carries %s. Running an older build on "
        "a newer schema is only safe across migrations that add; one that renamed or "
        "dropped something will fail when it is used.",
        ", ".join(f"{version} ({applied[version]})" for version in newer),
    )


def _applied_migrations(conn: sqlite3.Connection) -> dict[int, str]:
    """version -> name, as recorded."""
    return {row[0]: row[1] for row in conn.execute(f"SELECT version, name FROM {HISTORY_TABLE}")}


def _apply(conn: sqlite3.Connection, migration: Migration, data_dir: Path) -> bool:
    """
    Run one migration in its own transaction. Returns False if, by the time the
    write lock was ours, another runner had already committed it.
    """
    try:
        with write_transaction(conn):
            if migration.version in _applied_migrations(conn):
                conn.execute("ROLLBACK")  # nothing to write; release the lock
                return False
            for statement in migration.statements:
                conn.execute(statement)
            if migration.data is not None:
                migration.data(conn, data_dir)
            conn.execute(
                f"INSERT INTO {HISTORY_TABLE} (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, encode_timestamp(utcnow())),
            )
    except BaseException as e:
        raise MigrationError(
            f"Migration {migration.version} ({migration.name}) failed and was rolled back: {e}"
        ) from e
    return True


def _after_commit(step: Callable[[Path], None], migration: Migration, data_dir: Path) -> None:
    try:
        step(data_dir)
    except Exception:
        logger.warning(
            "Post-commit step of migration %d (%s) failed; the migration itself "
            "is committed and will not run again",
            migration.version,
            migration.name,
            exc_info=True,
        )
