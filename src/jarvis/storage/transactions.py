"""
Transaction control for the persistent store.

Connections are opened in autocommit mode (`isolation_level=None`) so that
transactions are never started implicitly; this is the one place a write
transaction is begun and ended. The migration runner and the repositories
both go through it, so the rules — take the write lock first, roll back on
any exit that is not a clean commit — cannot drift apart between them.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

__all__ = ["write_transaction"]


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """
    A write transaction on `conn`: committed when the block finishes (an early
    `return` included), rolled back if the body raises. A body that has ended
    the transaction itself — say, rolled back before returning — is left alone.

    BEGIN IMMEDIATE takes the write lock before the first read, so a
    read-then-write block never races another writer on the same rows, and two
    starters on a fresh file queue behind each other instead of failing
    mid-transaction.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if conn.in_transaction:
        conn.execute("COMMIT")
