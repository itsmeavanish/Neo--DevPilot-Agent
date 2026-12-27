"""
The database handle: one SQLite file, opened per operation, always migrated.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from jarvis.core.logging import get_logger
from jarvis.storage.migrations import MIGRATIONS, Migration, run_migrations

logger = get_logger("jarvis.storage.database")

#: How long a writer waits for the file lock before "database is locked".
BUSY_TIMEOUT_SECONDS = 5.0

__all__ = ["Database", "default_database", "default_database_path"]


class Database:
    """
    A handle to one SQLite file.

    Constructing a handle touches nothing; the first `connection()`, `transaction()`
    or `migrate()` creates the parent directory, the file, and applies the
    schema migrations. Every operation opens its own short-lived connection, so
    a handle is safe to share between threads (FastAPI's threadpool and the
    event loop) without locks of its own.
    """

    def __init__(self, path: Path | str, *, migrations: tuple[Migration, ...] = MIGRATIONS) -> None:
        self.path = Path(os.path.abspath(os.fspath(path)))
        self._migrations = migrations
        self._migrated = False
        self._lock = threading.Lock()

    @property
    def data_dir(self) -> Path:
        """The directory holding the database file."""
        return self.path.parent

    def migrate(self) -> list[Migration]:
        """Apply pending migrations. Idempotent; returns the ones this call applied."""
        if self._migrated:
            return []
        with self._lock:
            if self._migrated:
                return []
            conn = self._open()
            try:
                ran = run_migrations(conn, self._migrations, data_dir=self.data_dir)
            finally:
                conn.close()
            self._migrated = True
        return ran

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """A fresh connection to the migrated database, in autocommit mode."""
        self.migrate()
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """
        A write transaction on a fresh connection: committed on normal exit,
        rolled back if the body raises.

        IMMEDIATE takes the write lock before the first read, so a
        read-then-write body never races another writer on the same rows.
        """
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn


def default_database_path() -> Path:
    """`jarvis.db` under the configured data dir (`JARVIS_DATA_DIR`), like the chat DB."""
    from jarvis.config import get_settings
    return Path(get_settings().data_dir) / "jarvis.db"


def default_database() -> Database:
    """
    The process-wide handle for the configured data dir.

    One handle per data dir: a handle remembers that it has migrated, so the
    rest of the process reuses it instead of re-checking on every call. The
    handle is keyed by the path the settings resolve to, so a change of
    `JARVIS_DATA_DIR` yields a fresh handle.
    """
    global _handle, _handle_path
    path = default_database_path()
    with _handle_lock:
        if _handle is None or _handle_path != path:
            _handle = Database(path)
            _handle_path = path
        return _handle


_handle: Database | None = None
_handle_path: Path | None = None
_handle_lock = threading.Lock()
