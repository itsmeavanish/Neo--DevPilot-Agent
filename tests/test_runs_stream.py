"""
The ReAct stream records into a Run (issue #30): `POST /project/ai/agent-stream`
with a `run_id` writes its steps into that run's event log and opens with an
additive `run` frame. Without a `run_id` nothing is recorded and every frame
is what it was before.

Driven with a fake LLM provider and a registered fake tool — no network.
"""

import json
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from jarvis.storage import Database, RunRepository
from tests.redaction_fixtures import FAKE_ROUTER_KEY, leaky_output, leaky_output_masked
from tests.runs_fixtures import WORKSPACE

DEVICE = "AB12CD"
DONE = "data: [DONE]\n\n"
TOOL = "run_test_tool"


@pytest.fixture()
def client():
    from jarvis.main import app

    return TestClient(app)


@pytest.fixture()
def store(fresh_data_dir) -> RunRepository:
    """The store behind the API: `jarvis.db` in the configured data dir."""
    return RunRepository(Database(fresh_data_dir / "jarvis.db"))


class ScriptedProvider:
    """Stands in for the LLM provider: calls the tool on its first turn,
    quotes what it saw on its second — unredacted, as a model would."""

    def __init__(self, answer: str | Exception = "Done."):
        self.answer = answer
        self.turns = 0

    async def chat_with_tools(self, messages, system, tools):
        from jarvis.llm.client import LLMResponse

        self.turns += 1
        if self.turns == 1:
            text = json.dumps({"action": "tool_call", "tool": TOOL, "args": {"path": "README.md"}})
        else:
            if isinstance(self.answer, Exception):
                raise self.answer
            text = json.dumps({"action": "final_answer", "answer": self.answer})
        return LLMResponse(content=text, model="fake")


@pytest.fixture()
def leaky_tool(monkeypatch):
    """A registered tool whose output carries credentials, like a read `.env`
    would; and the fake provider the stream will run on."""
    import jarvis.llm.ai_service
    from jarvis.core.constants import RiskLevel
    from jarvis.tools.base import BaseTool, ToolResult
    from jarvis.tools.registry import tool_registry

    class LeakyTool(BaseTool):
        name: ClassVar[str] = TOOL
        description: ClassVar[str] = "Returns output that contains credentials."
        risk_level: ClassVar[RiskLevel] = RiskLevel.LOW
        schema: ClassVar[dict] = {"type": "object", "properties": {}}

        async def execute(self, params: dict) -> ToolResult:
            return ToolResult.success(leaky_output())

    tool_registry.register(LeakyTool)
    asked: list[str | None] = []

    async def fake_client(*, preferred_provider="auto", model=None):
        asked.append(model)
        return ScriptedProvider(fake_client.answer)

    fake_client.answer = "Done."

    monkeypatch.setattr(jarvis.llm.ai_service, "get_streaming_llm_client", fake_client)
    yield fake_client
    tool_registry.unregister(LeakyTool.name)


def _open(client) -> str:
    response = client.post(
        "/api/v1/runs", json={"device_id": DEVICE, "workspace": WORKSPACE, "intent": "show the service key"}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _stream(client, **extra) -> tuple[int, str]:
    body = {"message": "show the service key", "max_steps": 4, "pairing_code": DEVICE} | extra
    with client.stream("POST", "/project/ai/agent-stream", json=body) as response:
        return response.status_code, "".join(response.iter_text())


def _frames(body: str) -> list[dict]:
    assert DONE in body, "the stream must end with [DONE]"
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ") and line != "data: [DONE]"]


def _log(store, run_id: str) -> list[tuple[str, str | None]]:
    """The event log as `(type, kind)` — `kind` is set on `step` events only."""
    return [(e.type, e.payload.get("kind")) for e in store.events(run_id)]


class TestStreamRecordsIntoTheRun:
    def test_the_steps_are_recorded_and_the_run_frame_comes_first(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id)

        assert status == 200
        frames = _frames(body)
        assert frames[0]["type"] == "run"
        assert frames[0]["run_id"] == run_id
        assert frames[0]["run"]["status"] == "running"
        assert frames[1]["type"] == "session"  # the first frame the phone knew, now second
        # Every frame the phone got before is still there, in its order.
        assert [f["type"] for f in frames[2:]] == [
            "thinking", "tool_call", "tool_result", "thinking", "token", "done",
        ]

        run = store.get(run_id)
        assert run.status == "completed"
        assert run.finished_at is not None
        assert _log(store, run_id) == [
            ("status", None), ("step", "thinking"), ("tool_call", None), ("tool_result", None),
            ("step", "thinking"), ("step", "final_answer"), ("status", None),
        ]
        [call] = [e for e in store.events(run_id) if e.type == "tool_call"]
        [result] = [e for e in store.events(run_id) if e.type == "tool_result"]
        [answer] = [e for e in store.events(run_id) if e.payload.get("kind") == "final_answer"]
        assert call.payload == {"tool": TOOL, "args": {"path": "README.md"}, "step": 1}
        assert result.payload["tool"] == TOOL
        assert result.payload["result"]["output"] == leaky_output_masked()  # masked at write time
        assert answer.payload == {"kind": "final_answer", "content": "Done."}

    def test_the_run_frame_carries_the_record(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client)

        _, body = _stream(client, run_id=run_id)

        [run_frame] = [f for f in _frames(body) if f["type"] == "run"]
        assert run_frame["run"]["id"] == run_id
        assert run_frame["run"]["device_id"] == DEVICE
        assert run_frame["run"]["workspace"] == WORKSPACE
        assert run_frame["run"]["intent"] == "show the service key"
        assert FAKE_ROUTER_KEY not in body

    def test_the_run_records_what_drove_it(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client)

        _stream(client, run_id=run_id, model="groq/llama")

        run = store.get(run_id)
        assert run.model == "groq/llama"  # the model the phone pinned
        assert run.provider  # and the tier's provider, as the router chose it

    def test_without_a_run_id_nothing_is_recorded_and_the_frames_are_unchanged(
        self, client, no_admin_key, store, leaky_tool
    ):
        status, body = _stream(client)

        assert status == 200
        frames = _frames(body)
        assert frames[0]["type"] == "session"
        assert "run" not in {f["type"] for f in frames}
        assert [f["type"] for f in frames] == ["session", "thinking", "tool_call", "tool_result", "thinking", "token", "done"]
        assert store.list_runs() == []

    def test_an_unknown_run_id_is_refused_before_the_stream_starts(self, client, no_admin_key, store, leaky_tool):
        response = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": "no-such-run"},
        )

        assert response.status_code == 404
        assert "data:" not in response.text  # an HTTP error, not an SSE error frame
        assert store.list_runs() == []

    def test_a_run_can_be_streamed_once(self, client, no_admin_key, store, leaky_tool):
        """The second stream to arrive must not interleave its steps into a
        log that already belongs to the first."""
        run_id = _open(client)
        _stream(client, run_id=run_id)
        first_log = _log(store, run_id)

        response = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": run_id},
        )

        assert response.status_code == 409
        assert _log(store, run_id) == first_log

    def test_a_stream_that_loses_the_race_records_nothing_into_the_winners_log(
        self, client, no_admin_key, store, leaky_tool, monkeypatch
    ):
        """Between the request's check and its first frame another stream
        takes the run. The loser must leave the winner's log and status
        exactly as the winner is making them."""
        import jarvis.api.v1.mobile.agent_stream as endpoint

        checked = endpoint._recordable_run

        def another_stream_wins_meanwhile(request):
            run = checked(request)  # the check passes: the run is still pending
            store.start(run.id)  # …and then it is taken before this stream's first frame
            return run

        monkeypatch.setattr(endpoint, "_recordable_run", another_stream_wins_meanwhile)
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id)

        assert status == 200
        assert [f["type"] for f in _frames(body)] == ["error"]
        assert store.get(run_id).status == "running"  # the winner's, still being written
        assert _log(store, run_id) == [("status", None)]  # the winner's `running`, nothing else

    def test_a_run_that_belongs_to_another_device_is_refused(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client)  # DEVICE's run

        response = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": run_id, "pairing_code": "ef34gh"},
        )

        assert response.status_code == 409
        assert store.get(run_id).status == "pending"  # untouched

    def test_when_the_loop_fails_the_run_is_finished_as_failed_and_says_why(
        self, client, no_admin_key, store, leaky_tool
    ):
        from jarvis.core.exceptions import LLMConnectionError

        leaky_tool.answer = LLMConnectionError("router unreachable")
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id)

        assert status == 200
        frames = _frames(body)
        assert [f["type"] for f in frames[-2:]] == ["error", "done"]  # the stream's own shape, unchanged
        run = store.get(run_id)
        assert run.status == "failed"
        assert run.finished_at is not None
        kinds = _log(store, run_id)
        assert kinds[-2] == ("step", "error")
        assert kinds[-1] == ("status", None)
        [error] = [e for e in store.events(run_id) if e.payload.get("kind") == "error"]
        assert "router unreachable" in error.payload["content"]

    def test_the_record_survives_a_restart(self, client, no_admin_key, store, tmp_path, leaky_tool):
        run_id = _open(client)
        _stream(client, run_id=run_id)

        restarted = RunRepository(Database(tmp_path / "jarvis.db"))

        assert restarted.get(run_id).status == "completed"
        assert len(restarted.events(run_id)) == 7

    def test_a_stream_that_ends_without_a_done_frame_leaves_the_run_failed_not_running_forever(
        self, client, no_admin_key, store, leaky_tool, monkeypatch
    ):
        """No provider: the stream returns after its `error` frame, with no
        `done`. Nothing is recording any more, and the record must not keep
        claiming something is. (A phone that hangs up mid-stream ends the
        generator through the same `finally`.)"""
        import jarvis.llm.ai_service

        async def no_client(*, preferred_provider="auto", model=None):
            return None

        monkeypatch.setattr(jarvis.llm.ai_service, "get_streaming_llm_client", no_client)
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id)

        assert status == 200
        assert [f["type"] for f in _frames(body)] == ["run", "session", "error"]
        run = store.get(run_id)
        assert run.status == "failed"
        assert run.finished_at is not None
        assert _log(store, run_id) == [("status", None), ("step", "error"), ("status", None)]


HEALTHY = ["run", "session", "thinking", "tool_call", "tool_result", "thinking", "token", "done"]


class TestTheStoreFailingDoesNotTakeTheStreamDown:
    """The run is a record of the stream; the stream is the user's. When the
    store stops taking events the phone gets exactly the frames it would have
    got, and the run is left for the next start to end."""

    @pytest.fixture()
    def warnings(self, monkeypatch) -> list:
        import jarvis.api.v1.mobile.agent_stream as endpoint

        logged: list[dict] = []
        monkeypatch.setattr(endpoint.logger, "warning", lambda *a, **k: logged.append({"args": a, "kwargs": k}))
        return logged

    def test_the_store_dies_at_the_second_step(self, client, no_admin_key, fresh_data_dir, store, leaky_tool, monkeypatch, warnings):
        import sqlite3

        real_append = RunRepository.append_event
        attempts: list[str] = []

        def append_until_it_dies(self, run_id, event_type, payload, **kwargs):
            attempts.append(event_type)
            if len(attempts) == 2:  # the second step: the tool call
                raise sqlite3.OperationalError("database is locked")
            return real_append(self, run_id, event_type, payload, **kwargs)

        monkeypatch.setattr(RunRepository, "append_event", append_until_it_dies)
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id)

        assert status == 200
        assert [f["type"] for f in _frames(body)] == HEALTHY
        assert DONE in body
        assert attempts == ["step", "tool_call"]  # gave up after the failure, not one try per step
        assert len(warnings) == 1 and warnings[0]["kwargs"].get("exc_info") is True
        assert _log(store, run_id) == [("status", None), ("step", "thinking")]
        assert store.get(run_id).status == "running"  # the next start ends it; a failing store cannot

    def test_a_run_pruned_after_its_last_step(self, client, no_admin_key, fresh_data_dir, store, leaky_tool, monkeypatch, warnings):
        """Retention deleted the run between its last event and the stream's
        end: nothing left to finish, nothing left to abandon, nothing raised
        out of the `finally`."""
        real_append = RunRepository.append_event

        def append_then_lose_the_run(self, run_id, event_type, payload, **kwargs):
            event = real_append(self, run_id, event_type, payload, **kwargs)
            if payload.get("kind") == "final_answer":
                with Database(fresh_data_dir / "jarvis.db").connection() as conn:
                    conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            return event

        monkeypatch.setattr(RunRepository, "append_event", append_then_lose_the_run)
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id)

        assert status == 200
        assert [f["type"] for f in _frames(body)] == HEALTHY
        assert DONE in body
        assert store.get(run_id) is None
        assert len(warnings) == 1  # the finish found nothing; the abandon did not try again

    def test_the_store_dies_on_the_first_write(self, client, no_admin_key, fresh_data_dir, store, leaky_tool, monkeypatch, warnings):
        import sqlite3

        def start_refused(self, run_id, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(RunRepository, "start", start_refused)
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id)

        assert status == 200
        assert [f["type"] for f in _frames(body)] == HEALTHY[1:]  # unrecorded: no `run` frame, the rest as always
        assert DONE in body
        assert store.get(run_id).status == "pending"  # never claimed
        assert len(warnings) == 1
