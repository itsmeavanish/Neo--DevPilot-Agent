"""
Persistent store: one SQLite database under the data dir.

Durable security state — enrolled device credentials, phone sessions — and
the record of every coding run live in ``jarvis.db`` beside the chat DB,
created and versioned by an ordered, idempotent migration runner
(`migrations`). Secrets are stored as SHA-256 hashes, never plaintext; a
test reads the raw file to keep it that way. What a run writes is redacted
before it is written (`runs`), and the retention policy for runs is
`run_retention`.

On the Render free tier the disk is ephemeral: the file survives restarts but
not redeploys, exactly like the JSON files it replaces. That is a property of
the hosting plan, not of this store — point `JARVIS_DATA_DIR` at a mounted
persistent disk to keep the state across deploys.
"""

from jarvis.storage.columns import hash_token
from jarvis.storage.credentials import (
    DeviceAlreadyEnrolledError,
    DeviceCredentialRepository,
)
from jarvis.storage.database import Database, default_database, default_database_path
from jarvis.storage.migrations import MIGRATIONS, Migration, MigrationError, run_migrations
from jarvis.storage.phone_sessions import (
    IssuedPhoneSession,
    PhoneSession,
    PhoneSessionRepository,
)
from jarvis.storage.run_retention import (
    RUN_RETENTION_INTERVAL,
    prune_runs,
    retention_loop,
    retention_period,
)
from jarvis.storage.runs import (
    AGENT_PATHS,
    APPROVAL_DECISIONS,
    EVENT_TYPES,
    FINISHED_STATUSES,
    RUN_STATUSES,
    Run,
    RunApproval,
    RunEndedError,
    RunEvent,
    RunReceipt,
    RunRepository,
    UnknownRunError,
)

__all__ = [
    "Database",
    "default_database",
    "default_database_path",
    "Migration",
    "MigrationError",
    "MIGRATIONS",
    "run_migrations",
    "DeviceAlreadyEnrolledError",
    "DeviceCredentialRepository",
    "hash_token",
    "IssuedPhoneSession",
    "PhoneSession",
    "PhoneSessionRepository",
    "AGENT_PATHS",
    "APPROVAL_DECISIONS",
    "EVENT_TYPES",
    "FINISHED_STATUSES",
    "RUN_STATUSES",
    "Run",
    "RunApproval",
    "RunEvent",
    "RunEndedError",
    "RunReceipt",
    "RunRepository",
    "UnknownRunError",
    "RUN_RETENTION_INTERVAL",
    "prune_runs",
    "retention_loop",
    "retention_period",
]
