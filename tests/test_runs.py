"""
Coding runs (issue #30): the Run record with its ordered Event log, its
Approvals and Receipts on the persistent store, and the retention sweep.

Seams under test (pre-agreed in the ticket): the run repository against a
tmp-path database, retention. Tests observe the store through its public API;
where the assertion is about the file itself ("a planted token is not on
disk", "a pruned run left no orphans") they read the raw tables.

Every secret is a fake, low-entropy placeholder (tests/redaction_fixtures.py).
"""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Iterator

import pytest

from jarvis.security.redact import REDACTED, register_secret, unregister_secret
from jarvis.storage import Database
from jarvis.storage.runs import EVENT_TYPES, RunEvent, RunRepository
from tests.redaction_fixtures import (
    FAKE_ROUTER_KEY,
    OPAQUE,
    PASSWORD,
    UNSHAPED_KEY,
    curl_user,
    leaky_output,
    leaky_output_masked,
)
from tests.runs_fixtures import (
    DAY,
    NOW,
    OTHER_WORKSPACE,
    PATCH_HASH,
    PYTEST,
    RETENTION,
    REVISION,
    T0,
    WORKSPACE,
)


@pytest.fixture()
def db(tmp_path) -> Database:
    return Database(tmp_path / "jarvis.db")


@pytest.fixture()
def runs(db) -> RunRepository:
    return RunRepository(db)


def _restarted(tmp_path) -> RunRepository:
    """A repository on a handle opened after a "process restart" — the
    previous handle is dropped, every connection is new."""
    return RunRepository(Database(tmp_path / "jarvis.db"))


@contextmanager
def _open_raw(tmp_path) -> Iterator[sqlite3.Connection]:
    """A plain connection, outside the store's own API, to observe the file."""
    conn = sqlite3.connect(tmp_path / "jarvis.db")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _store_bytes(tmp_path) -> bytes:
    """Everything the store has on disk: the database file and any journal
    beside it."""
    return b"".join(p.read_bytes() for p in sorted(tmp_path.glob("jarvis.db*")))


class TestRunRecord:
    def test_a_run_survives_a_restart(self, tmp_path, runs):
        created = runs.create("ab12cd", workspace=WORKSPACE, intent="fix the failing test", now=T0)

        found = _restarted(tmp_path).get(created.id)

        assert found == created
        assert found.status == "pending"
        assert found.device_id == "AB12CD"  # canonical, like every other Device id key
        assert found.workspace == WORKSPACE
        assert found.agent_path == "react"
        assert found.created_at == T0 and found.created_at.utcoffset() == timedelta(0)
        assert found.finished_at is None

    def test_what_a_run_is_told_about_itself_comes_back(self, runs):
        created = runs.create(
            "ab12cd",
            workspace=WORKSPACE,
            intent="fix the failing test",
            agent_path="claude",
            base_revision="3a1f9c2",
            provider="freellm",
            model="groq/llama",
            now=T0,
        )

        found = runs.get(created.id)

        assert (found.agent_path, found.base_revision) == ("claude", "3a1f9c2")
        assert (found.provider, found.model) == ("freellm", "groq/llama")

    def test_an_unknown_run_is_none_not_an_error(self, runs):
        assert runs.get("no-such-run") is None

    @pytest.mark.parametrize("missing", ["", "   ", None])
    def test_a_run_is_bound_to_a_device_and_a_workspace(self, runs, missing):
        with pytest.raises(ValueError, match="device_id"):
            runs.create(missing, workspace=WORKSPACE, intent="fix")
        with pytest.raises(ValueError, match="workspace"):
            runs.create("ab12cd", workspace=missing, intent="fix")

    def test_an_agent_path_that_is_not_one_of_the_two_is_refused(self, runs):
        with pytest.raises(ValueError, match="agent_path"):
            runs.create("ab12cd", workspace=WORKSPACE, intent="fix", agent_path="jules")


def _append(runs, run_id: str, kinds, *, start=T0):
    """One event per kind, a second apart; returns them as recorded."""
    return [
        runs.append_event(run_id, kind, {"n": n}, now=start + n * timedelta(seconds=1))
        for n, kind in enumerate(kinds, start=1)
    ]


class TestEventLog:
    KINDS = ["status", "tool_call", "tool_result", "step"]

    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    def test_every_event_in_the_vocabulary_can_be_recorded(self, runs, event_type):
        """Exactly the eight the ticket names, shared with the Claude path
        (#36) — including the ones nothing produces yet."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        recorded = runs.append_event(run.id, event_type, {"n": 1})

        assert recorded.type == event_type
        assert [e.type for e in runs.events(run.id)] == [event_type]

    def test_the_vocabulary_is_the_one_the_ticket_named(self):
        assert EVENT_TYPES == (
            "step", "tool_call", "tool_result", "proposal", "approval", "test_run", "receipt", "status",
        )

    def test_events_come_back_in_the_order_they_were_recorded(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        recorded = _append(runs, run.id, self.KINDS)

        assert [e.seq for e in recorded] == [1, 2, 3, 4]
        events = runs.events(run.id)
        assert [e.seq for e in events] == [1, 2, 3, 4]
        assert [e.type for e in events] == self.KINDS
        assert [e.payload for e in events] == [{"n": 1}, {"n": 2}, {"n": 3}, {"n": 4}]
        assert events[0].run_id == run.id
        assert events[0].created_at == T0 + timedelta(seconds=1)

    def test_events_survive_a_restart(self, tmp_path, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        recorded = _append(runs, run.id, self.KINDS)

        assert _restarted(tmp_path).events(run.id) == recorded

    def test_after_seq_returns_exactly_the_tail(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        _append(runs, run.id, ["step"] * 5)

        tails = {
            after: [e.seq for e in runs.events(run.id, after_seq=after)]
            for after in (0, 3, 5, 6)
        }

        assert tails == {0: [1, 2, 3, 4, 5], 3: [4, 5], 5: [], 6: []}

    def test_a_page_is_at_most_limit_events_long_and_still_the_tail(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        _append(runs, run.id, ["step"] * 5)

        assert [e.seq for e in runs.events(run.id, after_seq=1, limit=2)] == [2, 3]
        assert [e.seq for e in runs.events(run.id, limit=2)] == [1, 2]

    @pytest.mark.parametrize("not_a_type", ["thinking", "FINAL", "", None, 3])
    def test_an_event_type_outside_the_vocabulary_is_refused(self, runs, not_a_type):
        """The vocabulary is closed so that every reader — the Claude path
        (#36) included — can be total over it."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        with pytest.raises(ValueError, match="type"):
            runs.append_event(run.id, not_a_type, {})
        assert runs.events(run.id) == []

    @pytest.mark.parametrize("not_an_object", ["text", ["a", "b"], 3, None])
    def test_an_event_payload_is_an_object(self, runs, not_an_object):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        with pytest.raises(ValueError, match="payload"):
            runs.append_event(run.id, "step", not_an_object)

    def test_no_events_for_an_unknown_run(self, runs):
        assert runs.events("no-such-run") == []

    def test_an_event_cannot_be_appended_to_an_unknown_run(self, runs):
        from jarvis.storage.runs import UnknownRunError

        with pytest.raises(UnknownRunError, match="no-such-run"):
            runs.append_event("no-such-run", "step", {})

    def test_an_event_that_is_not_json_still_lands(self, runs):
        """Tool output is anything: bytes, a datetime, a nested object. What
        the append hands back is the event as it will be read back."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        recorded = runs.append_event(
            run.id, "tool_result",
            {"output": b"\xff\xfe", "at": T0, "deep": {"x": [1.5, True]}, "pair": (1, 2)},
            now=T0,
        )

        assert recorded == RunEvent(
            run_id=run.id, seq=1, type="tool_result",
            payload={
                "output": "b'\\xff\\xfe'", "at": "2026-12-30 09:00:00+00:00",
                "deep": {"x": [1.5, True]}, "pair": [1, 2],  # a tuple is a list once stored
            },
            created_at=T0,
        )
        assert runs.events(run.id) == [recorded]

    def test_appending_an_event_touches_the_run(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=T0)

        runs.append_event(run.id, "step", {}, now=T0 + timedelta(minutes=3))

        assert runs.get(run.id).updated_at == T0 + timedelta(minutes=3)

    def test_concurrent_appends_never_share_a_seq(self, db, runs):
        """Writers on other threads — FastAPI's threadpool beside the event
        loop. The log must come out as one sequence: no number twice, none
        missing, and each writer's own events in the order it wrote them."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        writers, each = 8, 12

        def hammer(writer: int) -> None:
            for n in range(each):
                RunRepository(db).append_event(run.id, "step", {"writer": writer, "n": n})

        with ThreadPoolExecutor(max_workers=writers) as pool:
            list(pool.map(hammer, range(writers)))

        events = runs.events(run.id, limit=1000)
        assert [e.seq for e in events] == list(range(1, writers * each + 1))
        written = {(e.payload["writer"], e.payload["n"]) for e in events}
        assert len(written) == writers * each  # nothing lost, nothing twice
        for writer in range(writers):
            mine = [e.payload["n"] for e in events if e.payload["writer"] == writer]
            assert mine == list(range(each))


class TestReceipts:
    def test_a_receipt_says_what_ran(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        receipt = runs.record_receipt(
            run.id, command=PYTEST, cwd=WORKSPACE, exit_code=0, duration_ms=4210, now=T0 + timedelta(minutes=1)
        )

        assert (receipt.command, receipt.cwd, receipt.exit_code, receipt.duration_ms) == (
            PYTEST, WORKSPACE, 0, 4210,
        )
        assert receipt.recorded_at == T0 + timedelta(minutes=1)
        assert runs.receipts(run.id) == [receipt]

    def test_a_command_that_never_exited_has_no_exit_status(self, runs):
        """Killed on timeout: there is a receipt, and no status to report."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        receipt = runs.record_receipt(run.id, command="npm run build", exit_code=None, duration_ms=120_000)

        assert receipt.exit_code is None
        assert receipt.cwd is None
        assert runs.receipts(run.id) == [receipt]

    def test_a_receipt_is_also_an_event_in_the_log(self, runs):
        """One timeline: the log shows the command between the steps around it."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        runs.append_event(run.id, "step", {"n": 1}, now=T0)
        receipt = runs.record_receipt(
            run.id, command=PYTEST, cwd=WORKSPACE, exit_code=1, duration_ms=4210, now=T0 + timedelta(seconds=1)
        )
        runs.append_event(run.id, "step", {"n": 2}, now=T0 + timedelta(seconds=2))

        events = runs.events(run.id)
        assert [e.type for e in events] == ["step", "receipt", "step"]
        [as_event] = [e for e in events if e.type == "receipt"]
        assert as_event.payload == {
            "receipt_id": receipt.id, "command": PYTEST, "cwd": WORKSPACE,
            "exit_code": 1, "duration_ms": 4210,
        }

    def test_receipts_survive_a_restart(self, tmp_path, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        receipt = runs.record_receipt(run.id, command=PYTEST, exit_code=0, duration_ms=10)

        assert _restarted(tmp_path).receipts(run.id) == [receipt]

    @pytest.mark.parametrize("no_command", ["", "   ", None, 3])
    def test_a_receipt_needs_a_command(self, runs, no_command):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        with pytest.raises(ValueError, match="command"):
            runs.record_receipt(run.id, command=no_command, exit_code=0, duration_ms=10)
        assert runs.receipts(run.id) == []

    @pytest.mark.parametrize("bad", [-1, 1.5, "10", None])
    def test_a_duration_is_a_non_negative_whole_number_of_milliseconds(self, runs, bad):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        with pytest.raises(ValueError, match="duration_ms"):
            runs.record_receipt(run.id, command=PYTEST, exit_code=0, duration_ms=bad)

    def test_a_receipt_for_an_unknown_run_is_refused_and_records_nothing(self, runs):
        from jarvis.storage.runs import UnknownRunError

        with pytest.raises(UnknownRunError):
            runs.record_receipt("no-such-run", command=PYTEST, exit_code=0, duration_ms=10)

        assert runs.events("no-such-run") == []


def _bound() -> dict:
    """A well-formed approval: everything an Approval is bound to."""
    return {
        "base_revision": REVISION, "patch_hash": PATCH_HASH, "decision": "approved", "decided_by": "phone",
    }


class TestApprovals:
    def test_an_approval_is_bound_to_the_revision_and_the_patch(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", base_revision=REVISION)

        approval = runs.record_approval(
            run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="approved",
            decided_by="phone", now=T0 + timedelta(minutes=1),
        )

        assert (approval.base_revision, approval.patch_hash) == (REVISION, PATCH_HASH)
        assert (approval.decision, approval.decided_by) == ("approved", "phone")
        assert approval.decided_at == T0 + timedelta(minutes=1)
        assert runs.approvals(run.id) == [approval]

    def test_a_rejection_is_recorded_too(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        runs.record_approval(run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="rejected", decided_by="phone")

        [approval] = runs.approvals(run.id)
        assert approval.decision == "rejected"

    def test_an_approval_is_also_an_event_in_the_log(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        runs.append_event(run.id, "proposal", {"patch_hash": PATCH_HASH}, now=T0)
        approval = runs.record_approval(
            run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="approved",
            decided_by="phone", now=T0 + timedelta(seconds=1),
        )

        events = runs.events(run.id)
        assert [e.type for e in events] == ["proposal", "approval"]
        assert events[1].payload == {
            "approval_id": approval.id, "base_revision": REVISION, "patch_hash": PATCH_HASH,
            "decision": "approved", "decided_by": "phone",
        }

    def test_approvals_survive_a_restart(self, tmp_path, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        approval = runs.record_approval(
            run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="approved", decided_by="phone"
        )

        assert _restarted(tmp_path).approvals(run.id) == [approval]

    @pytest.mark.parametrize("field", ["patch_hash", "base_revision"])
    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_an_approval_must_name_the_patch_and_the_revision(self, runs, field, blank):
        """An approval bound to nothing approves anything."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        bound = _bound() | {field: blank}

        with pytest.raises(ValueError, match=field):
            runs.record_approval(run.id, **bound)
        assert runs.approvals(run.id) == []

    @pytest.mark.parametrize("not_a_decision", ["APPROVED", "approve", "yes", "", None, True])
    def test_a_decision_is_approve_or_reject(self, runs, not_a_decision):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        with pytest.raises(ValueError, match="decision"):
            runs.record_approval(
                run.id, base_revision=REVISION, patch_hash=PATCH_HASH,
                decision=not_a_decision, decided_by="phone",
            )

    @pytest.mark.parametrize("nobody", ["", "   ", None])
    def test_an_approval_says_who_decided(self, runs, nobody):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        with pytest.raises(ValueError, match="decided_by"):
            runs.record_approval(
                run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="approved", decided_by=nobody
            )

    def test_an_approval_for_an_unknown_run_is_refused_and_records_nothing(self, runs):
        from jarvis.storage.runs import UnknownRunError

        with pytest.raises(UnknownRunError):
            runs.record_approval(
                "no-such-run", base_revision=REVISION, patch_hash=PATCH_HASH,
                decision="approved", decided_by="phone",
            )

        assert runs.events("no-such-run") == []


class TestStatus:
    def test_starting_moves_a_pending_run_to_running_and_logs_it(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=T0)

        assert runs.start(run.id, now=T0 + timedelta(minutes=1)) is True

        started = runs.get(run.id)
        assert started.status == "running"
        assert started.updated_at == T0 + timedelta(minutes=1)
        assert started.finished_at is None
        assert [(e.type, e.payload) for e in runs.events(run.id)] == [("status", {"status": "running"})]

    def test_starting_names_what_drives_the_run(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        runs.start(run.id, provider="freellm", model="groq/llama")

        started = runs.get(run.id)
        assert (started.provider, started.model) == ("freellm", "groq/llama")

    def test_a_run_starts_once(self, runs):
        """The second stream to arrive is refused — it must not interleave
        its events into a log that is already being written."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        runs.start(run.id)

        assert runs.start(run.id) is False

        assert [e.seq for e in runs.events(run.id)] == [1]

    def test_finishing_records_how_it_ended_and_when(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=T0)
        runs.start(run.id, now=T0 + timedelta(seconds=1))

        assert runs.finish(run.id, "completed", now=T0 + timedelta(minutes=2)) is True

        done = runs.get(run.id)
        assert done.status == "completed"
        assert done.finished_at == T0 + timedelta(minutes=2)
        assert done.updated_at == done.finished_at
        assert [(e.type, e.payload) for e in runs.events(run.id)] == [
            ("status", {"status": "running"}), ("status", {"status": "completed"}),
        ]

    def test_a_failed_run_is_finished_too(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        runs.start(run.id)

        runs.finish(run.id, "failed")

        done = runs.get(run.id)
        assert done.status == "failed" and done.finished_at is not None

    def test_only_a_running_run_can_be_finished(self, runs):
        """A run nobody started is not "failed" — it is still waiting."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")

        assert runs.finish(run.id, "failed") is False

        assert runs.get(run.id).status == "pending"
        assert runs.events(run.id) == []

    def test_finishing_twice_changes_nothing(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        runs.start(run.id)
        runs.finish(run.id, "completed", now=T0)

        assert runs.finish(run.id, "failed", now=T0 + timedelta(minutes=1)) is False

        assert runs.get(run.id).status == "completed"
        assert len(runs.events(run.id)) == 2

    @pytest.mark.parametrize("not_an_ending", ["running", "pending", "COMPLETE", "", None])
    def test_finishing_needs_an_ending(self, runs, not_an_ending):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix")
        runs.start(run.id)

        with pytest.raises(ValueError, match="status"):
            runs.finish(run.id, not_an_ending)

    def test_starting_or_finishing_an_unknown_run_is_refused(self, runs):
        from jarvis.storage.runs import UnknownRunError

        with pytest.raises(UnknownRunError):
            runs.start("no-such-run")
        with pytest.raises(UnknownRunError):
            runs.finish("no-such-run", "completed")


class TestAbandoning:
    """A run left `running` with nothing recording it — the stream's `finally`
    noticed the stream was over. Ending it is ONE step: a `finish` that lands
    meanwhile finds either a run still to finish or one already ended, never
    a log with something after its terminal status."""

    NOTE = "Stream closed before the run finished"

    def _running(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=T0)
        runs.start(run.id, now=T0)
        return run

    def test_a_running_run_ends_failed_and_the_log_says_why(self, runs):
        run = self._running(runs)

        assert runs.abandon(run.id, reason="stream_closed", note=self.NOTE, now=T0 + MINUTE) is True

        ended = runs.get(run.id)
        assert (ended.status, ended.finished_at) == ("failed", T0 + MINUTE)
        assert [(e.type, e.payload) for e in runs.events(run.id)] == [
            ("status", {"status": "running"}),
            ("step", {"kind": "error", "content": self.NOTE}),
            ("status", {"status": "failed", "reason": "stream_closed"}),
        ]

    def test_the_note_is_optional_when_the_log_already_says_why(self, runs):
        run = self._running(runs)
        runs.append_event(run.id, "step", {"kind": "error", "content": "No AI provider available"}, now=T0)

        assert runs.abandon(run.id, reason="stream_closed", now=T0 + MINUTE) is True

        assert [(e.type, e.payload) for e in runs.events(run.id)][-2:] == [
            ("step", {"kind": "error", "content": "No AI provider available"}),
            ("status", {"status": "failed", "reason": "stream_closed"}),
        ]

    @pytest.mark.parametrize("how_it_was_left", ["pending", "completed", "failed"])
    def test_a_run_that_is_not_running_is_left_exactly_as_it_is(self, runs, how_it_was_left):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=T0)
        if how_it_was_left != "pending":
            runs.start(run.id, now=T0)
            runs.finish(run.id, how_it_was_left, now=T0 + MINUTE)
        before, log_before = runs.get(run.id), runs.events(run.id)

        assert runs.abandon(run.id, reason="stream_closed", note=self.NOTE, now=T0 + 2 * MINUTE) is False

        assert runs.get(run.id) == before
        assert runs.events(run.id) == log_before  # nothing lands after a terminal status

    def test_abandoning_an_unknown_run_is_refused(self, runs):
        from jarvis.storage.runs import UnknownRunError

        with pytest.raises(UnknownRunError):
            runs.abandon("no-such-run", reason="stream_closed")

    def test_a_reason_outside_the_vocabulary_is_refused(self, runs):
        run = self._running(runs)

        with pytest.raises(ValueError, match="reason"):
            runs.abandon(run.id, reason="because")

        assert runs.get(run.id).status == "running"

    @pytest.mark.parametrize("how_it_ended", ["completed", "failed", "abandoned"])
    def test_nothing_lands_in_the_log_of_an_ended_run(self, runs, how_it_ended):
        """The log closes with the run. A write that was already in flight
        when the run ended — a step whose thread outlived the cancelled
        stream that was recording it — finds the log closed and is refused."""
        run = self._running(runs)
        runs.append_event(run.id, "step", {"n": 1}, now=T0)
        if how_it_ended == "abandoned":
            runs.abandon(run.id, reason="stream_closed", now=T0 + MINUTE)
        else:
            runs.finish(run.id, how_it_ended, now=T0 + MINUTE)
        log_before = runs.events(run.id)

        from jarvis.storage.runs import RunEndedError

        with pytest.raises(RunEndedError, match="ended"):
            runs.append_event(run.id, "step", {"n": 2}, now=T0 + 2 * MINUTE)
        with pytest.raises(RunEndedError):
            runs.record_receipt(run.id, command=PYTEST, exit_code=0, duration_ms=1, now=T0 + 2 * MINUTE)
        with pytest.raises(RunEndedError):
            runs.record_approval(
                run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="approved",
                decided_by="phone", now=T0 + 2 * MINUTE,
            )

        assert runs.events(run.id) == log_before
        assert runs.receipts(run.id) == []
        assert runs.approvals(run.id) == []
        assert runs.get(run.id).updated_at == T0 + MINUTE  # untouched, not even the clock

    def test_a_finish_that_arrives_while_abandon_is_writing_waits_then_finds_nothing(self, db, runs, monkeypatch):
        """The interleaving, forced: the moment abandoning holds the write
        lock, another writer tries to finish the run as completed. It waits
        for the lock, and by then there is nothing left to finish."""
        import threading

        run = self._running(runs)
        real_transaction = db.transaction
        main_thread = threading.current_thread()
        finish_results: list[bool] = []

        @contextmanager
        def transaction_raced_by_a_finish():
            if threading.current_thread() is not main_thread:  # the competing writer: a plain transaction
                with real_transaction() as conn:
                    yield conn
                return
            waiter = threading.Thread(
                target=lambda: finish_results.append(runs.finish(run.id, "completed"))
            )
            try:
                with real_transaction() as conn:  # abandoning's transaction, lock held from here
                    waiter.start()
                    yield conn
            finally:
                # After the commit, when the lock is free and the waiter can finish.
                waiter.join(timeout=10)

        monkeypatch.setattr(db, "transaction", transaction_raced_by_a_finish)

        assert runs.abandon(run.id, reason="stream_closed", note=self.NOTE, now=T0 + MINUTE) is True

        assert finish_results == [False]
        assert [e.type for e in runs.events(run.id)] == ["status", "step", "status"]
        assert runs.get(run.id).status == "failed"


class TestInterruptedByRestart:
    """`abandon` only runs when the stream's `finally` does. A process that
    died mid-stream leaves its run `running` with no recorder anywhere; the
    next start ends it, saying why."""

    def _left(self, runs, how: str):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent=how, now=NOW - DAY)
        if how != "pending":
            runs.start(run.id, now=NOW - DAY)
            if how != "running":
                runs.finish(run.id, how, now=NOW - DAY)
        return runs.get(run.id)

    def test_what_was_running_when_the_process_died_is_failed(self, runs):
        running = self._left(runs, "running")
        others = {how: self._left(runs, how) for how in ("pending", "completed", "failed")}
        logs_before = {how: runs.events(run.id) for how, run in others.items()}

        assert runs.fail_interrupted(now=NOW) == 1

        ended = runs.get(running.id)
        assert (ended.status, ended.finished_at) == ("failed", NOW)
        assert (runs.events(running.id)[-1].type, runs.events(running.id)[-1].payload) == (
            "status", {"status": "failed", "reason": "process_restarted"},
        )
        for how, snapshot in others.items():
            assert runs.get(snapshot.id) == snapshot  # a finished run is untouched, so is a waiting one
            assert runs.events(snapshot.id) == logs_before[how]

    def test_the_second_start_finds_nothing_left_to_do(self, runs):
        self._left(runs, "running")

        assert runs.fail_interrupted(now=NOW) == 1
        assert runs.fail_interrupted(now=NOW + MINUTE) == 0


MINUTE = timedelta(minutes=1)


def _seed(runs) -> tuple:
    """Four runs: two devices, two workspaces, a minute apart."""
    return (
        runs.create("ab12cd", workspace=WORKSPACE, intent="first", now=T0),
        runs.create("ab12cd", workspace=WORKSPACE, intent="second", now=T0 + MINUTE),
        runs.create("ef34gh", workspace=WORKSPACE, intent="other device", now=T0 + 2 * MINUTE),
        runs.create("ab12cd", workspace=OTHER_WORKSPACE, intent="other workspace", now=T0 + 3 * MINUTE),
    )


def _ids(runs_list) -> list[str]:
    return [run.id for run in runs_list]


class TestListingRuns:
    def test_a_devices_runs_newest_first(self, runs):
        first, second, other_device, other_workspace = _seed(runs)

        listed = runs.list_runs(device_id="ab12cd")

        assert _ids(listed) == [other_workspace.id, second.id, first.id]
        assert listed[0] == other_workspace  # whole records, not just ids

    def test_a_workspaces_runs_newest_first_whatever_the_device(self, runs):
        first, second, other_device, other_workspace = _seed(runs)

        assert _ids(runs.list_runs(workspace=WORKSPACE)) == [other_device.id, second.id, first.id]

    def test_a_devices_runs_in_one_workspace(self, runs):
        first, second, other_device, other_workspace = _seed(runs)

        assert _ids(runs.list_runs(device_id="ab12cd", workspace=WORKSPACE)) == [second.id, first.id]

    def test_everything_newest_first_when_unfiltered(self, runs):
        seeded = _seed(runs)

        assert _ids(runs.list_runs()) == _ids(reversed(seeded))

    def test_a_page_ends_exactly_where_the_next_begins(self, runs):
        _seed(runs)

        newest = runs.list_runs(device_id="ab12cd", limit=1)
        middle = runs.list_runs(device_id="ab12cd", limit=1, before=(newest[0].created_at, newest[0].id))
        oldest = runs.list_runs(device_id="ab12cd", limit=1, before=(middle[0].created_at, middle[0].id))
        beyond = runs.list_runs(device_id="ab12cd", limit=1, before=(oldest[0].created_at, oldest[0].id))

        assert [len(page) for page in (newest, middle, oldest)] == [1, 1, 1]
        assert _ids(newest + middle + oldest) == _ids(runs.list_runs(device_id="ab12cd"))
        assert beyond == []

    def test_runs_created_in_the_same_instant_still_page_cleanly(self, runs):
        """Two runs in one microsecond: the tie is broken by id, so paging
        past one of them does not skip or repeat the other."""
        x = runs.create("ab12cd", workspace=WORKSPACE, intent="x", now=T0)
        y = runs.create("ab12cd", workspace=WORKSPACE, intent="y", now=T0)

        [first] = runs.list_runs(limit=1)
        [second] = runs.list_runs(limit=1, before=(T0, first.id))

        assert {first.id, second.id} == {x.id, y.id}

    def test_a_device_matches_in_any_case_and_trimmed(self, runs):
        first, second, other_device, other_workspace = _seed(runs)

        assert _ids(runs.list_runs(device_id=" ab12cd ")) == [other_workspace.id, second.id, first.id]

    def test_nothing_for_an_unknown_device_or_workspace(self, runs):
        _seed(runs)

        assert runs.list_runs(device_id="zzzzzz") == []
        assert runs.list_runs(workspace=r"C:\nowhere") == []

    def test_a_limit_of_zero_is_no_runs(self, runs):
        _seed(runs)

        assert runs.list_runs(limit=0) == []


class TestRetention:
    def _finished(self, runs, *, created: datetime, ended: datetime):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=created)
        runs.start(run.id, now=ended - timedelta(minutes=1))
        runs.finish(run.id, "completed", now=ended)
        return runs.get(run.id)  # the run as it ended, not as it was created

    def test_a_run_nobody_has_touched_for_the_policy_period_is_removed(self, runs):
        old = self._finished(runs, created=NOW - RETENTION - DAY, ended=NOW - RETENTION - DAY)
        young = self._finished(runs, created=NOW - RETENTION + DAY, ended=NOW - RETENTION + DAY)

        assert runs.prune(older_than=RETENTION, now=NOW) == 1

        assert runs.get(old.id) is None
        assert runs.get(young.id) == young

    def test_a_finished_run_counts_from_when_it_finished(self, runs):
        """A run that took eleven days is kept thirty days after it ended,
        not thirty after it began."""
        long_run = self._finished(runs, created=NOW - RETENTION - 11 * DAY, ended=NOW - RETENTION + DAY)

        runs.prune(older_than=RETENTION, now=NOW)

        assert runs.get(long_run.id) == long_run

    def test_a_run_still_moving_is_never_pruned(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=NOW - RETENTION - 40 * DAY)
        runs.start(run.id, now=NOW - timedelta(hours=1))
        runs.append_event(run.id, "step", {"n": 1}, now=NOW - timedelta(minutes=5))

        runs.prune(older_than=RETENTION, now=NOW)

        survivor = runs.get(run.id)
        assert survivor.status == "running"  # forty days old, alive an hour ago: kept
        assert survivor.updated_at == NOW - timedelta(minutes=5)
        assert len(runs.events(run.id)) == 2

    @pytest.mark.parametrize("how_it_was_left", ["pending", "running"])
    def test_an_abandoned_run_goes_too_whatever_its_status(self, runs, how_it_was_left):
        """A run that stopped without finishing — never started, or the
        stream that was recording it died — must not live forever."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=NOW - RETENTION - DAY)
        if how_it_was_left == "running":
            runs.start(run.id, now=NOW - RETENTION - DAY)

        assert runs.prune(older_than=RETENTION, now=NOW) == 1

        assert runs.get(run.id) is None

    def test_the_boundary_is_strict(self, runs):
        """Exactly thirty days is still inside the policy; a microsecond
        past it is not."""
        kept = self._finished(runs, created=NOW - RETENTION - DAY, ended=NOW - RETENTION)
        gone = self._finished(
            runs, created=NOW - RETENTION - DAY, ended=NOW - RETENTION - timedelta(microseconds=1)
        )

        assert runs.prune(older_than=RETENTION, now=NOW) == 1

        assert runs.get(gone.id) is None
        assert runs.get(kept.id) == kept

    def _finished_with_a_log(self, runs, *, created: datetime, ended: datetime):
        """A completed run that called a tool, was approved and ran a test —
        written while it was `running`, as the log being open requires."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=created)
        runs.start(run.id, now=created)
        at = ended - timedelta(minutes=1)  # every write at the run's own time, not the real clock
        runs.append_event(run.id, "tool_call", {"tool": "read_file"}, now=at)
        runs.record_approval(
            run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="approved",
            decided_by="phone", now=at,
        )
        runs.record_receipt(run.id, command=PYTEST, exit_code=0, duration_ms=10, now=at)
        runs.finish(run.id, "completed", now=ended)
        return runs.get(run.id)

    def test_prune_takes_everything_that_hangs_off_the_run(self, tmp_path, runs):
        old = self._finished_with_a_log(
            runs, created=NOW - RETENTION - 2 * DAY, ended=NOW - RETENTION - DAY
        )
        young = self._finished_with_a_log(runs, created=NOW - DAY, ended=NOW - timedelta(hours=1))

        assert runs.prune(older_than=RETENTION, now=NOW) == 1

        # Through the API: the survivor kept all three.
        types = [e.type for e in runs.events(young.id)]
        assert types == ["status", "tool_call", "approval", "receipt", "status"]
        assert len(runs.approvals(young.id)) == 1
        assert len(runs.receipts(young.id)) == 1
        # The pruned run left no orphans behind — readable only here, since
        # the API has no way to show the children of a run that is gone.
        with _open_raw(tmp_path) as conn:
            leftovers = {
                table: conn.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (old.id,)).fetchone()[0]
                for table in ("run_events", "run_approvals", "run_receipts")
            }
        assert leftovers == {"run_events": 0, "run_approvals": 0, "run_receipts": 0}

    def test_prune_reports_how_many_and_has_nothing_to_do_the_second_time(self, runs):
        for days in (31, 32, 33):
            runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=NOW - days * DAY)
        runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=NOW - DAY)

        assert runs.prune(older_than=RETENTION, now=NOW) == 3
        assert runs.prune(older_than=RETENTION, now=NOW) == 0
        assert len(runs.list_runs()) == 1

    @pytest.mark.parametrize("not_a_period", [timedelta(0), -DAY])
    def test_a_retention_of_nothing_would_delete_every_run_and_is_refused(self, runs, not_a_period):
        runs.create("ab12cd", workspace=WORKSPACE, intent="fix", now=NOW - DAY)

        with pytest.raises(ValueError, match="older_than"):
            runs.prune(older_than=not_a_period, now=NOW)

        assert len(runs.list_runs()) == 1


def _assert_never_on_disk(tmp_path, *secrets: str) -> None:
    """Read the file, not the API: nothing redacted may exist anywhere on
    disk in a form that could be replayed — journal pages included."""
    raw = _store_bytes(tmp_path)
    for secret in secrets:
        assert secret.encode() not in raw, f"{secret[:6]}… is on disk"


class TestRedactionAtWriteTime:
    """A Run is the record of what an agent did on a laptop, and tool output
    quotes credentials. Everything is masked before it is written, as a
    structure (`redact_obj`) — never by a pattern over serialised JSON."""

    def test_a_tool_result_quoting_credentials_is_masked_in_the_log_and_never_on_disk(
        self, tmp_path, runs
    ):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="read the .env")

        event = runs.append_event(run.id, "tool_result", {"tool": "read_file", "result": leaky_output()})

        assert event.payload == {"tool": "read_file", "result": leaky_output_masked()}
        assert _restarted(tmp_path).events(run.id) == [event]
        _assert_never_on_disk(
            tmp_path, FAKE_ROUTER_KEY.removeprefix("freellmapi-"), OPAQUE, PASSWORD
        )

    def test_the_intent_is_masked_too(self, tmp_path, runs):
        run = runs.create(
            "ab12cd", workspace=WORKSPACE, intent=f"call the router with {FAKE_ROUTER_KEY} and retry"
        )

        assert run.intent == "call the router with freellmapi-[REDACTED] and retry"
        assert runs.get(run.id).intent == run.intent
        _assert_never_on_disk(tmp_path, FAKE_ROUTER_KEY.removeprefix("freellmapi-"))

    def test_a_credential_named_argument_is_masked_whole(self, tmp_path, runs):
        """Whatever it looks like: under a name that says "credential" the
        value goes, even when no shape would give it away."""
        unshaped = "0a1b" * 16
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="call the API")

        event = runs.append_event(
            run.id, "tool_call", {"tool": "http_get", "args": {"url": "https://api.test/v1", "api_key": unshaped}}
        )

        assert event.payload["args"] == {"url": "https://api.test/v1", "api_key": REDACTED}
        _assert_never_on_disk(tmp_path, unshaped)

    def test_a_secret_registered_where_it_was_minted_is_masked_wherever_it_shows_up(self, runs):
        """No shape at all: only the registry knows it (as with a device
        token or a phone session)."""
        register_secret(UNSHAPED_KEY)
        try:
            run = runs.create("ab12cd", workspace=WORKSPACE, intent="x")

            event = runs.append_event(run.id, "step", {"content": f"authenticated as {UNSHAPED_KEY}"})

            assert event.payload == {"content": f"authenticated as {REDACTED}"}
        finally:
            unregister_secret(UNSHAPED_KEY)

    def test_a_receipt_keeps_the_command_and_loses_the_password(self, tmp_path, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="clone the repo")

        receipt = runs.record_receipt(run.id, command=curl_user(f"alice:{PASSWORD}"), exit_code=0, duration_ms=10)

        assert receipt.command == curl_user("alice:[REDACTED]")
        [as_event] = [e for e in runs.events(run.id) if e.type == "receipt"]
        assert as_event.payload["command"] == curl_user("alice:[REDACTED]")
        _assert_never_on_disk(tmp_path, PASSWORD)

    def test_an_error_object_in_a_payload_is_stored_as_its_redacted_text(self, tmp_path, runs):
        # An object, not its text: json would write str(error) after redaction.
        error = RuntimeError(f"clone failed: https://alice:{PASSWORD}@h/r.git")
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="clone")

        event = runs.append_event(run.id, "step", {"error": error})

        assert event.payload == {"error": "clone failed: https://alice:[REDACTED]@h/r.git"}
        _assert_never_on_disk(tmp_path, PASSWORD)

    def test_evidence_stays_readable(self, runs):
        """#53's other rule: nothing is masked for looking opaque. A commit
        SHA and a patch hash are what an Approval is bound to."""
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="fix", base_revision="1f2e3d4c5b6a79880706152433425160718293a4")
        approval = runs.record_approval(
            run.id, base_revision="1f2e3d4c5b6a79880706152433425160718293a4",
            patch_hash=PATCH_HASH, decision="approved", decided_by="phone",
        )

        assert approval.base_revision == "1f2e3d4c5b6a79880706152433425160718293a4"
        assert approval.patch_hash == PATCH_HASH

    def test_ordinary_content_is_stored_verbatim(self, runs):
        run = runs.create("ab12cd", workspace=WORKSPACE, intent="summarise")

        event = runs.append_event(
            run.id,
            "tool_result",
            {"output": "line1\nline2 é — \ttab \"quoted\" back\\slash", "token_count": 12, "counts": [1, 2, 3]},
        )

        assert event.payload == {
            "output": "line1\nline2 é — \ttab \"quoted\" back\\slash", "token_count": 12, "counts": [1, 2, 3],
        }


# ─────────────────────────────────────────────────────────────────────────────
# The policy and the sweep: what the server does with `prune`, on its own clock.
# ─────────────────────────────────────────────────────────────────────────────


def _settings(monkeypatch, **env):
    """Drive settings through the environment (pydantic-settings reads env,
    not monkeypatched attributes) and hand back the refreshed object."""
    from jarvis.config import get_settings

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return get_settings()


@pytest.fixture()
def boot_app(fresh_data_dir, isolated_home):
    """Boot the real app against an isolated home, on demand — so a test can
    seed the store before the lifespan runs (logging, migrations, tools,
    heartbeat — and the retention sweep)."""
    import logging

    from fastapi.testclient import TestClient

    from jarvis.devices.agent_registry import get_agent_registry
    from jarvis.main import app

    @contextmanager
    def _boot():
        # setup_logging() reconfigures the process-wide `jarvis` logger, which
        # would blind caplog for every test that runs after this one. Put it back.
        jarvis_root = logging.getLogger("jarvis")
        logging_before = (jarvis_root.handlers[:], jarvis_root.level, jarvis_root.propagate)
        # The heartbeat pings and sweeps whatever other suites left in the
        # singleton registry; those agents are theirs, not this test's.
        registry = get_agent_registry()
        agents_before = dict(registry.agents)
        try:
            with TestClient(app) as client:
                yield client
        finally:
            registry.agents.clear()
            registry.agents.update(agents_before)
            jarvis_root.handlers[:] = logging_before[0]
            jarvis_root.setLevel(logging_before[1])
            jarvis_root.propagate = logging_before[2]

    return _boot


class TestRetentionPolicy:
    def test_the_policy_is_thirty_days_unless_configured(self, monkeypatch, fresh_data_dir):
        from jarvis.storage.run_retention import retention_period

        _settings(monkeypatch, JARVIS_RUN_RETENTION_DAYS="7")
        assert retention_period() == timedelta(days=7)

        monkeypatch.delenv("JARVIS_RUN_RETENTION_DAYS")
        _settings(monkeypatch)
        assert retention_period() == timedelta(days=30)

    @pytest.mark.parametrize("days", ["0", "-5"])
    def test_a_policy_that_would_delete_everything_is_refused_by_the_setting(self, monkeypatch, fresh_data_dir, days):
        """pydantic validates the env var before any sweep can read it."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="run_retention_days"):
            _settings(monkeypatch, JARVIS_RUN_RETENTION_DAYS=days)

    @pytest.mark.parametrize("days", ["36501", "99999999999999999999"])
    def test_a_policy_no_timedelta_could_hold_is_refused_at_boot_not_at_the_sweep(
        self, monkeypatch, fresh_data_dir, days
    ):
        """It validated, and then the sweep died on the overflow — once a day,
        for the life of the process."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="run_retention_days"):
            _settings(monkeypatch, JARVIS_RUN_RETENTION_DAYS=days)

    def test_the_longest_policy_is_a_hundred_years(self, monkeypatch, fresh_data_dir):
        from jarvis.storage.run_retention import retention_period

        _settings(monkeypatch, JARVIS_RUN_RETENTION_DAYS="36500")

        assert retention_period() == timedelta(days=36500)

    def test_nothing_the_package_exports_shadows_one_of_its_modules(self):
        """`jarvis.storage.run_retention` was the policy function, not the
        module: one re-export bound the name to two things, and a reader
        following the attribute never reached the module."""
        import sys

        import jarvis.storage as package

        shadowed = sorted(
            name
            for name, value in vars(package).items()
            if (module := sys.modules.get(f"{package.__name__}.{name}")) is not None and value is not module
        )

        assert shadowed == []

    def test_the_sweep_prunes_the_configured_store_by_the_configured_policy(
        self, monkeypatch, fresh_data_dir
    ):
        """Through the default handle: the data dir the server is configured
        with, not a test's own database."""
        from jarvis.storage.run_retention import prune_runs

        _settings(monkeypatch, JARVIS_RUN_RETENTION_DAYS="30")
        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))
        old = store.create("ab12cd", workspace=WORKSPACE, intent="old", now=NOW - RETENTION - DAY)
        young = store.create("ab12cd", workspace=WORKSPACE, intent="young", now=NOW - DAY)

        assert prune_runs(now=NOW) == 1

        assert store.get(old.id) is None
        assert store.get(young.id) == young


class TestRetentionSweep:
    async def test_the_sweep_runs_at_startup_and_again_after_each_interval(self):
        from jarvis.storage.run_retention import retention_loop

        sweeps = []

        async def sweep():
            sweeps.append(len(sweeps))

        task = asyncio.create_task(retention_loop(interval=timedelta(0), sweep=sweep))
        try:
            for _ in range(20):
                await asyncio.sleep(0)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert len(sweeps) >= 3  # once at startup, then again and again

    async def test_a_failing_sweep_does_not_stop_the_next_one(self):
        from jarvis.storage.run_retention import retention_loop

        attempts: list[int] = []  # one entry per sweep, in order; never runs out

        async def sweep():
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise RuntimeError("database is locked")
            return 0

        task = asyncio.create_task(retention_loop(interval=timedelta(0), sweep=sweep))
        try:
            for _ in range(200):
                if len(attempts) >= 3:
                    break
                await asyncio.sleep(0)
        finally:
            task.cancel()

        assert len(attempts) >= 3  # the error was logged and the loop went on

    def test_starting_the_app_prunes_what_is_old_by_the_real_clock(self, boot_app, fresh_data_dir):
        from jarvis.storage.columns import utcnow

        # Seeded in the file the app will open, before its lifespan runs.
        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))
        old = store.create("ab12cd", workspace=WORKSPACE, intent="old", now=utcnow() - RETENTION - DAY)
        young = store.create("ab12cd", workspace=WORKSPACE, intent="young", now=utcnow())

        with boot_app() as client:
            client.get("/health")  # lets the event loop run what startup scheduled

        assert store.get(old.id) is None
        assert store.get(young.id) == young

    def test_starting_the_app_ends_what_was_running_when_the_last_process_died(self, boot_app, fresh_data_dir):
        """Seeded in the file the app will open: a run mid-stream when the
        process died, beside one that finished and one never started."""
        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))
        crashed = store.create("ab12cd", workspace=WORKSPACE, intent="crashed")
        store.start(crashed.id)
        done = store.create("ab12cd", workspace=WORKSPACE, intent="done")
        store.start(done.id)
        store.finish(done.id, "completed")
        done = store.get(done.id)
        waiting = store.create("ab12cd", workspace=WORKSPACE, intent="waiting")

        with boot_app() as client:
            client.get("/health")

        ended = store.get(crashed.id)
        assert ended.status == "failed"
        last = store.events(crashed.id)[-1]
        assert (last.type, last.payload) == ("status", {"status": "failed", "reason": "process_restarted"})
        assert store.get(done.id) == done
        assert store.get(waiting.id).status == "pending"
