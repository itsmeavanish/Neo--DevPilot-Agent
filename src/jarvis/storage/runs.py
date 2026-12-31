"""
Coding-run repository: the Run record, its ordered Event log, its Approvals
and Receipts (issue #30).

A Run is one delegated change on one Device (CONTEXT.md, "Coding runs"). What
happened during it is an append-only log: every Event takes the next `seq`
inside the write transaction, so events come back in the order they were
recorded and two writers never share a number. Approvals and Receipts are rows
of their own — an Approval is bound to a base revision and a patch hash, a
Receipt says what ran — and each is written as an event in the same
transaction, so the log stays the one timeline.

Everything written here is redacted first (`redact_obj`). A Run is the record
of what an agent did on a laptop, and tool output quotes credentials; what is
on disk never held one.

The status of a Run moves one way: ``pending`` (created) → ``running`` (a
stream is recording into it) → ``completed`` | ``failed``. ``start`` is the
one atomic step, so two streams can never interleave their events in one log.
Retention deletes a run nobody has touched for the policy period, whatever
its status, with everything that hangs off it.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from jarvis.core.identifiers import normalize_device_id
from jarvis.security.redact import redact_obj
from jarvis.storage.columns import as_utc, decode_timestamp, encode_timestamp, utcnow
from jarvis.storage.database import Database

__all__ = [
    "ABANDON_REASONS",
    "AGENT_PATHS",
    "APPROVAL_DECISIONS",
    "EVENT_TYPES",
    "FINISHED_STATUSES",
    "RUN_STATUSES",
    "AbandonReason",
    "AgentPath",
    "ApprovalDecision",
    "EventType",
    "FinishedStatus",
    "Run",
    "RunApproval",
    "RunEndedError",
    "RunEvent",
    "RunReceipt",
    "RunRepository",
    "RunStatus",
    "UnknownRunError",
]

# Each vocabulary below is written once, as a Literal; the tuple beside it is
# what a runtime check reads, derived from it (`get_args`).

#: The two coding-run paths (CONTEXT.md, "Agent path"). Jules is dispatch-only.
AgentPath = Literal["react", "claude"]
AGENT_PATHS = get_args(AgentPath)

#: One way: pending → running → completed | failed. A finished run does not
#: change again — until #35 resumes one.
RunStatus = Literal["pending", "running", "completed", "failed"]
RUN_STATUSES = get_args(RunStatus)
FinishedStatus = Literal["completed", "failed"]
FINISHED_STATUSES = get_args(FinishedStatus)

#: The event vocabulary. Small on purpose, and shared with the Claude path
#: (#36): a `step` is anything the agent said (reasoning, an answer, a phase).
EventType = Literal[
    "step", "tool_call", "tool_result", "proposal", "approval", "test_run", "receipt", "status",
]
EVENT_TYPES = get_args(EventType)

ApprovalDecision = Literal["approved", "rejected"]
APPROVAL_DECISIONS = get_args(ApprovalDecision)

#: Why a run ended `failed` without its stream saying so: the stream was cut
#: off (`stream_closed`), or the process recording it is gone
#: (`process_restarted`). The `status` event carries it as `reason`.
AbandonReason = Literal["stream_closed", "process_restarted"]
ABANDON_REASONS = get_args(AbandonReason)

#: The statuses in which a run is over.
FAILED: FinishedStatus = "failed"


class UnknownRunError(LookupError):
    """A write named a run that is not there — never created, or pruned."""


class RunEndedError(ValueError):
    """A write named a run whose log is closed: it ended as `completed` or
    `failed`, and nothing lands in a log after its terminal status."""


@dataclass(frozen=True)
class Run:
    """One run. Timestamps are timezone-aware UTC."""
    id: str
    device_id: str
    workspace: str
    intent: str
    agent_path: AgentPath
    base_revision: str | None
    provider: str | None
    model: str | None
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "device_id": self.device_id,
            "workspace": self.workspace,
            "intent": self.intent,
            "agent_path": self.agent_path,
            "base_revision": self.base_revision,
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
            "created_at": encode_timestamp(self.created_at),
            "updated_at": encode_timestamp(self.updated_at),
            "finished_at": encode_timestamp(self.finished_at) if self.finished_at is not None else None,
        }


@dataclass(frozen=True)
class RunReceipt:
    """What ran on the laptop for a run (CONTEXT.md, "Receipt")."""
    id: str
    run_id: str
    command: str
    cwd: str | None
    exit_code: int | None
    duration_ms: int
    recorded_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "command": self.command,
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "recorded_at": encode_timestamp(self.recorded_at),
        }


@dataclass(frozen=True)
class RunApproval:
    """The phone user's decision on a Proposal (CONTEXT.md, "Approval"),
    bound to the base revision and the patch hash it was given for."""
    id: str
    run_id: str
    base_revision: str
    patch_hash: str
    decision: ApprovalDecision
    decided_by: str
    decided_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "base_revision": self.base_revision,
            "patch_hash": self.patch_hash,
            "decision": self.decision,
            "decided_by": self.decided_by,
            "decided_at": encode_timestamp(self.decided_at),
        }


@dataclass(frozen=True)
class RunEvent:
    """One line of a run's log. `payload` is what was recorded, redacted."""
    run_id: str
    seq: int
    type: EventType
    payload: dict[str, Any]
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "type": self.type,
            "payload": self.payload,
            "created_at": encode_timestamp(self.created_at),
        }


_SELECT_RUN = """
SELECT id, device_id, workspace, intent, agent_path, base_revision, provider, model,
       status, created_at, updated_at, finished_at
  FROM runs
"""


def _instant(now: datetime | None) -> datetime:
    """`now`, or the clock: always timezone-aware UTC."""
    return as_utc(now) if now is not None else utcnow()


def _required(value: object, name: str) -> str:
    """A text field a row cannot do without — as a string, or a refusal."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value


class RunRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        device_id: str,
        *,
        workspace: str,
        intent: str,
        agent_path: AgentPath = "react",
        base_revision: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        now: datetime | None = None,
    ) -> Run:
        """
        A new run, `pending`, bound to `device_id` and `workspace`.

        `intent` is what the user asked for. `agent_path` is one of
        `AGENT_PATHS`; the base revision, provider and model may be unknown
        yet (`None`) — `start` can name what drives the run later.
        """
        did = normalize_device_id(device_id)
        if not did:
            raise ValueError("device_id is required — a Run is work on one Device")
        _required(workspace, "workspace")
        _required(intent, "intent")
        if agent_path not in AGENT_PATHS:
            raise ValueError(f"agent_path must be one of {AGENT_PATHS}, got {agent_path!r}")
        created_at = encode_timestamp(_instant(now))
        row = redact_obj(
            {
                "id": uuid.uuid4().hex,
                "device_id": did,
                "workspace": workspace,
                "intent": intent,
                "agent_path": agent_path,
                "base_revision": base_revision,
                "provider": provider,
                "model": model,
                "status": "pending",
                "created_at": created_at,
                "updated_at": created_at,
                "finished_at": None,
            }
        )
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO runs (id, device_id, workspace, intent, agent_path, base_revision,
                                  provider, model, status, created_at, updated_at, finished_at)
                VALUES (:id, :device_id, :workspace, :intent, :agent_path, :base_revision,
                        :provider, :model, :status, :created_at, :updated_at, :finished_at)
                """,
                row,
            )
        return _run(row)  # the record as stored, redaction included

    def get(self, run_id: str) -> Run | None:
        """The run, or None if there is none (never created, or pruned)."""
        with self._db.connection() as conn:
            row = conn.execute(_SELECT_RUN + " WHERE id = ?", (run_id,)).fetchone()
        return _run(row) if row is not None else None

    def start(
        self,
        run_id: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """
        Move a `pending` run to `running`, and log it. False — and nothing
        written — if the run was not pending: already running, or finished.

        This is the one step two streams compete for, so it is one statement:
        the first to start a run owns its log. `provider` and `model` name
        what drives it, where the run did not know yet.
        """
        at = _instant(now)
        stamp = encode_timestamp(at)
        driver = redact_obj({"provider": provider, "model": model})
        with self._db.transaction() as conn:
            _require_run(conn, run_id)
            changed = conn.execute(
                """
                UPDATE runs
                   SET status = 'running',
                       provider = COALESCE(?, provider),
                       model = COALESCE(?, model),
                       updated_at = ?
                 WHERE id = ? AND status = 'pending'
                """,
                (driver["provider"], driver["model"], stamp, run_id),
            ).rowcount
            if changed:
                _append_event(conn, run_id, "status", {"status": "running"}, at)
        return changed == 1

    def finish(self, run_id: str, status: FinishedStatus, *, now: datetime | None = None) -> bool:
        """
        End a `running` run as `status`, stamp `finished_at`, and log it.
        False — and nothing written — if the run was not running: never
        started, or already finished.
        """
        if status not in FINISHED_STATUSES:
            raise ValueError(f"status must be one of {FINISHED_STATUSES}, got {status!r}")
        at = _instant(now)
        stamp = encode_timestamp(at)
        with self._db.transaction() as conn:
            _require_run(conn, run_id)
            changed = conn.execute(
                """
                UPDATE runs SET status = ?, finished_at = ?, updated_at = ?
                 WHERE id = ? AND status = 'running'
                """,
                (status, stamp, stamp, run_id),
            ).rowcount
            if changed:
                _append_event(conn, run_id, "status", {"status": status}, at)
        return changed == 1

    def abandon(
        self,
        run_id: str,
        *,
        reason: AbandonReason,
        note: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """
        End a `running` run as `failed` — nothing is recording it any more —
        and log why. `note`, if given, is written first as a `step` the phone
        user can read.

        One transaction: the conditional update, the note and the `status`
        event stand or fall together. A `finish` that lands meanwhile finds a
        run either still to end or already ended — never a log with something
        after its terminal status. False — and nothing written — if the run
        was not running.
        """
        if reason not in ABANDON_REASONS:
            raise ValueError(f"reason must be one of {ABANDON_REASONS}, got {reason!r}")
        at = _instant(now)
        stamp = encode_timestamp(at)
        with self._db.transaction() as conn:
            _require_run(conn, run_id)
            live = conn.execute(
                "SELECT 1 FROM runs WHERE id = ? AND status = 'running'", (run_id,)
            ).fetchone()
            if live is None:
                return False
            if note is not None:  # still `running`: the log is open for it
                _append_event(conn, run_id, "step", {"kind": "error", "content": note}, at)
            conn.execute(
                "UPDATE runs SET status = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                (FAILED, stamp, stamp, run_id),
            )
            _append_event(conn, run_id, "status", {"status": FAILED, "reason": reason}, at)
        return True

    def fail_interrupted(self, *, now: datetime | None = None) -> int:
        """
        End every run still `running` as `failed`, and return how many.

        For the server's start: a run `running` across a restart was being
        recorded by a process that no longer exists, and nothing else will
        ever end it. What a stream does when it sees itself ending is
        `abandon`.
        """
        at = _instant(now)
        stamp = encode_timestamp(at)
        with self._db.transaction() as conn:
            # Inside the write lock: this is the same set the update touches.
            interrupted = [
                row[0] for row in conn.execute("SELECT id FROM runs WHERE status = 'running'")
            ]
            conn.execute(
                "UPDATE runs SET status = ?, finished_at = ?, updated_at = ? WHERE status = 'running'",
                (FAILED, stamp, stamp),
            )
            for run_id in interrupted:
                _append_event(
                    conn, run_id, "status", {"status": FAILED, "reason": "process_restarted"}, at
                )
        return len(interrupted)

    def list_runs(
        self,
        *,
        device_id: str | None = None,
        workspace: str | None = None,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
    ) -> list[Run]:
        """
        Runs, newest first, at most `limit` of them.

        Filtered to one Device and/or one workspace; unfiltered, it is every
        run. `before` is the `(created_at, id)` of the last run on the
        previous page: the page that follows starts strictly older than it,
        whatever was created or pruned in between. Ties on `created_at` are
        broken by `id`, so no run is skipped or repeated across pages.
        """
        if device_id is not None:
            device_id = normalize_device_id(device_id)
        cursor_at = encode_timestamp(before[0]) if before else None
        with self._db.connection() as conn:
            rows = conn.execute(
                _SELECT_RUN
                + """
                 WHERE (:device_id IS NULL OR device_id = :device_id)
                   AND (:workspace IS NULL OR workspace = :workspace)
                   AND (:cursor_at IS NULL OR (created_at, id) < (:cursor_at, :cursor_id))
                 ORDER BY created_at DESC, id DESC
                 LIMIT :limit
                """,
                {
                    "device_id": device_id,
                    "workspace": workspace,
                    "cursor_at": cursor_at,
                    "cursor_id": before[1] if before else None,
                    "limit": max(limit, 0),
                },
            ).fetchall()
        return [_run(row) for row in rows]

    def append_event(
        self, run_id: str, event_type: EventType, payload: dict[str, Any], *, now: datetime | None = None
    ) -> RunEvent:
        """
        Add one event to the end of the run's log and return it, with the `seq`
        it took.

        The number is assigned inside the write transaction, so concurrent
        writers get distinct, increasing numbers and the log order is the
        commit order. Raises `UnknownRunError` for a run that is not there —
        an event can never be an orphan.
        """
        if event_type not in EVENT_TYPES:
            raise ValueError(f"event type must be one of {EVENT_TYPES}, got {event_type!r}")
        if not isinstance(payload, dict):
            raise ValueError(f"event payload must be an object, got {type(payload).__name__}")
        at = _instant(now)
        with self._db.transaction() as conn:
            _require_open(conn, run_id)
            event = _append_event(conn, run_id, event_type, payload, at)
            _touch(conn, run_id, at)
        return event

    def events(
        self, run_id: str, *, after_seq: int = 0, limit: int = 100
    ) -> list[RunEvent]:
        """
        The events after `after_seq`, in `seq` order, at most `limit` of them.

        `after_seq=0` is the whole log. Nothing for a run that is not there.
        """
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT seq, type, payload, created_at FROM run_events
                 WHERE run_id = ? AND seq > ?
                 ORDER BY seq
                 LIMIT ?
                """,
                (run_id, max(after_seq, 0), max(limit, 0)),
            ).fetchall()
        return [_event(run_id, row) for row in rows]

    def record_receipt(
        self,
        run_id: str,
        *,
        command: str,
        duration_ms: int,
        cwd: str | None = None,
        exit_code: int | None = None,
        now: datetime | None = None,
    ) -> RunReceipt:
        """
        What ran on the laptop for the run: the command, where, how it exited
        and how long it took. `exit_code` is None for a command that never
        exited (killed on timeout).

        The receipt is also appended to the event log, in the same
        transaction, so the timeline shows it where it happened.
        """
        _required(command, "command")
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
            raise ValueError(f"duration_ms must be a non-negative whole number, got {duration_ms!r}")
        if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
            raise ValueError(f"exit_code must be a whole number or None, got {exit_code!r}")
        if cwd is not None and not isinstance(cwd, str):
            raise ValueError(f"cwd must be text or None, got {cwd!r}")
        at = _instant(now)
        row = redact_obj(
            {
                "id": uuid.uuid4().hex,
                "run_id": run_id,
                "command": command,
                "cwd": cwd,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "recorded_at": encode_timestamp(at),
            }
        )
        with self._db.transaction() as conn:
            _require_open(conn, run_id)
            conn.execute(
                """
                INSERT INTO run_receipts (id, run_id, command, cwd, exit_code, duration_ms, recorded_at)
                VALUES (:id, :run_id, :command, :cwd, :exit_code, :duration_ms, :recorded_at)
                """,
                row,
            )
            _append_event(
                conn, run_id, "receipt",
                {
                    "receipt_id": row["id"],
                    "command": row["command"],
                    "cwd": row["cwd"],
                    "exit_code": row["exit_code"],
                    "duration_ms": row["duration_ms"],
                },
                at,
            )
            _touch(conn, run_id, at)
        return _receipt(row)

    def receipts(self, run_id: str) -> list[RunReceipt]:
        """Every receipt of the run, oldest first. Nothing for an unknown run."""
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, run_id, command, cwd, exit_code, duration_ms, recorded_at FROM run_receipts
                 WHERE run_id = ?
                 ORDER BY recorded_at, id
                """,
                (run_id,),
            ).fetchall()
        return [_receipt(row) for row in rows]

    def record_approval(
        self,
        run_id: str,
        *,
        base_revision: str,
        patch_hash: str,
        decision: ApprovalDecision,
        decided_by: str,
        now: datetime | None = None,
    ) -> RunApproval:
        """
        The phone user's decision on a Proposal, bound to the base revision
        and the patch hash it was given for — so a later reader can tell a
        still-valid approval from one a changed patch made stale.

        `decided_by` names the approver. Also appended to the event log, in
        the same transaction.
        """
        _required(base_revision, "base_revision")
        _required(patch_hash, "patch_hash")
        if decision not in APPROVAL_DECISIONS:
            raise ValueError(f"decision must be one of {APPROVAL_DECISIONS}, got {decision!r}")
        _required(decided_by, "decided_by")
        at = _instant(now)
        row = redact_obj(
            {
                "id": uuid.uuid4().hex,
                "run_id": run_id,
                "base_revision": base_revision,
                "patch_hash": patch_hash,
                "decision": decision,
                "decided_by": decided_by,
                "decided_at": encode_timestamp(at),
            }
        )
        with self._db.transaction() as conn:
            _require_open(conn, run_id)
            conn.execute(
                """
                INSERT INTO run_approvals (id, run_id, base_revision, patch_hash, decision, decided_by, decided_at)
                VALUES (:id, :run_id, :base_revision, :patch_hash, :decision, :decided_by, :decided_at)
                """,
                row,
            )
            _append_event(
                conn, run_id, "approval",
                {
                    "approval_id": row["id"],
                    "base_revision": row["base_revision"],
                    "patch_hash": row["patch_hash"],
                    "decision": row["decision"],
                    "decided_by": row["decided_by"],
                },
                at,
            )
            _touch(conn, run_id, at)
        return _approval(row)

    def approvals(self, run_id: str) -> list[RunApproval]:
        """Every approval of the run, oldest first. Nothing for an unknown run."""
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, run_id, base_revision, patch_hash, decision, decided_by, decided_at
                  FROM run_approvals
                 WHERE run_id = ?
                 ORDER BY decided_at, id
                """,
                (run_id,),
            ).fetchall()
        return [_approval(row) for row in rows]

    def prune(self, *, older_than: timedelta, now: datetime | None = None) -> int:
        """
        Delete every run nothing has happened to for `older_than`, with its
        events, approvals and receipts, and return how many went.

        The clock is `updated_at` — moved by every event, receipt, approval
        and status change — so a run that is still moving is never pruned, a
        finished one goes `older_than` after it finished, and one that was
        abandoned (never started, or its stream died) goes too, whatever its
        status. Strictly older: a run at exactly the boundary is kept.
        """
        if older_than <= timedelta(0):
            raise ValueError(f"older_than must be a positive period, got {older_than!r}")
        cutoff = encode_timestamp(_instant(now) - older_than)
        with self._db.transaction() as conn:
            # The child tables reference runs with ON DELETE CASCADE.
            return conn.execute("DELETE FROM runs WHERE updated_at < ?", (cutoff,)).rowcount


def _run(row) -> Run:
    """A `Run` from a row — a sqlite3.Row or the dict an insert was built from."""
    return Run(
        id=row["id"],
        device_id=row["device_id"],
        workspace=row["workspace"],
        intent=row["intent"],
        agent_path=row["agent_path"],
        base_revision=row["base_revision"],
        provider=row["provider"],
        model=row["model"],
        status=row["status"],
        created_at=decode_timestamp(row["created_at"]),
        updated_at=decode_timestamp(row["updated_at"]),
        finished_at=decode_timestamp(row["finished_at"]) if row["finished_at"] is not None else None,
    )


def _event(run_id: str, row) -> RunEvent:
    return RunEvent(
        run_id=run_id,
        seq=row["seq"],
        type=row["type"],
        payload=json.loads(row["payload"]),
        created_at=decode_timestamp(row["created_at"]),
    )


def _receipt(row) -> RunReceipt:
    return RunReceipt(
        id=row["id"],
        run_id=row["run_id"],
        command=row["command"],
        cwd=row["cwd"],
        exit_code=row["exit_code"],
        duration_ms=row["duration_ms"],
        recorded_at=decode_timestamp(row["recorded_at"]),
    )


def _approval(row) -> RunApproval:
    return RunApproval(
        id=row["id"],
        run_id=row["run_id"],
        base_revision=row["base_revision"],
        patch_hash=row["patch_hash"],
        decision=row["decision"],
        decided_by=row["decided_by"],
        decided_at=decode_timestamp(row["decided_at"]),
    )


def _dump(payload: Any) -> str:
    """An event payload as the text its column holds: redacted as a structure,
    then serialised once — no pattern ever runs over the serialised JSON."""
    return json.dumps(redact_obj(payload), default=str)


def _require_run(conn, run_id: str) -> None:
    """Inside a write transaction: refuse one that names no run."""
    known = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
    if known is None:
        raise UnknownRunError(f"No such run: {run_id!r}")


def _require_open(conn, run_id: str) -> None:
    """
    Inside a write transaction: refuse one that names no run, or a run whose
    log is closed. The check sits under the write lock, so a write that was
    in flight when the run ended — from a thread that outlived its caller —
    gets here after the ending committed, and is refused.
    """
    row = conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise UnknownRunError(f"No such run: {run_id!r}")
    if row["status"] in FINISHED_STATUSES:
        raise RunEndedError(f"Run {run_id!r} ended as {row['status']}; its log is closed")


def _append_event(
    conn, run_id: str, event_type: str, payload: dict[str, Any], at: datetime
) -> RunEvent:
    """
    The next event of a run, on an open write transaction; returns it as it
    will be read back. The write lock is held from BEGIN IMMEDIATE, so this
    read-then-write is one atomic step: concurrent writers queue behind each
    other and never take the same number.
    """
    text = _dump(payload)
    seq = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events WHERE run_id = ?", (run_id,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO run_events (run_id, seq, type, payload, created_at) VALUES (?, ?, ?, ?, ?)",
        (run_id, seq, event_type, text, encode_timestamp(at)),
    )
    return RunEvent(
        run_id=run_id, seq=seq, type=event_type, payload=json.loads(text), created_at=at
    )


def _touch(conn, run_id: str, at: datetime) -> None:
    """Everything that happens to a run moves `updated_at` — the clock
    retention reads."""
    conn.execute(
        "UPDATE runs SET updated_at = ? WHERE id = ?", (encode_timestamp(at), run_id)
    )
