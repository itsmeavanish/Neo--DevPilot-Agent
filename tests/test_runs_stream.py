"""
The ReAct stream records into a Run (issue #30): `POST /project/ai/agent-stream`
with a `run_id` writes its steps into that run's event log and opens with an
additive `run` frame. Without a `run_id` nothing is recorded and every frame
is what it was before.

Driven with a fake LLM provider and a registered fake tool — no network.
"""

import asyncio
import json
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from jarvis.storage import Database, RunEndedError, RunRepository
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


@pytest.fixture()
def warnings(monkeypatch) -> list:
    """Every warning the endpoint logs, captured before the logger sees it."""
    import jarvis.api.v1.mobile.agent_stream as endpoint

    logged: list[dict] = []
    monkeypatch.setattr(endpoint.logger, "warning", lambda *a, **k: logged.append({"args": a, "kwargs": k}))
    return logged


@pytest.fixture()
async def loop_reports() -> list[dict]:
    """Anything the loop would otherwise only log — a generator that
    "ignored GeneratorExit", a task whose exception was never retrieved."""
    reported: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: reported.append(context))
    return reported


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


def _open(client, **overrides) -> str:
    body = {"device_id": DEVICE, "workspace": WORKSPACE, "intent": "show the service key"} | overrides
    response = client.post("/api/v1/runs", json=body)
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
            json={"message": "show the service key", "max_steps": 4, "run_id": "no-such-run", "pairing_code": DEVICE},
        )

        assert _refusal(response) == (404, "run_not_found")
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
            json={"message": "show the service key", "max_steps": 4, "run_id": run_id, "pairing_code": DEVICE},
        )

        assert _refusal(response) == (409, "run_not_pending")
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
        assert response.json()["detail"]["error_type"] == "run_device_mismatch"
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


class TestTheFramesWithoutARunAreWhatTheyWere:
    """The permanent pin. A `run_id` adds a frame in front; it must not
    touch what the phone got before. This is the sequence of a scripted
    turn, whole, with only what legitimately varies normalised."""

    def test_the_exact_frames_of_a_scripted_turn(self, client, no_admin_key, fresh_data_dir, leaky_tool):
        import copy

        status, body = _stream(client)

        assert status == 200
        frames = _frames(body)
        assert [(f["type"], tuple(sorted(f))) for f in frames] == [
            ("session", ("session_id", "type")),
            ("thinking", ("content", "step", "type")),
            ("tool_call", ("args", "step", "tool", "type")),
            ("tool_result", ("duration_ms", "result", "step", "tool", "type")),
            ("thinking", ("content", "step", "type")),
            ("token", ("content", "type")),
            ("done", ("content", "type", "usage")),
        ]

        normalised = copy.deepcopy(frames)
        normalised[0]["session_id"] = "<session id>"
        normalised[3]["duration_ms"] = "<ms>"
        normalised[3]["result"]["metadata"]["timestamp"] = "<when>"
        assert normalised == [
            {"type": "session", "session_id": "<session id>"},
            {"type": "thinking", "content": "Reasoning about step 1...", "step": 1},
            {"type": "tool_call", "tool": "run_test_tool", "args": {"path": "README.md"}, "step": 1},
            {
                "type": "tool_result", "tool": "run_test_tool", "step": 1, "duration_ms": "<ms>",
                "result": {
                    "status": "success", "output": leaky_output_masked(), "error": None,
                    "metadata": {"timestamp": "<when>"},
                },
            },
            {"type": "thinking", "content": "Reasoning about step 2...", "step": 2},
            {"type": "token", "content": "Done."},
            {"type": "done", "content": "Done.", "usage": {
                "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            }},
        ]

    def test_if_routing_ever_raised_the_stream_would_still_open_with_session(
        self, client, no_admin_key, fresh_data_dir, leaky_tool, monkeypatch
    ):
        """Routing is pure today. Were it to raise, the phone must see what
        it saw before a `run_id` existed: `session`, then `error`."""
        import jarvis.llm.router as llm_router

        class BrokenRouter:
            def route(self, message, has_code_context=False):
                raise RuntimeError("no tier for this")

        monkeypatch.setattr(llm_router, "get_model_router", lambda: BrokenRouter())

        status, body = _stream(client)

        assert status == 200
        assert [f["type"] for f in _frames(body)] == ["session", "error"]
        assert DONE in body
        assert "no tier for this" in body


def _refusal(response) -> tuple[int, str]:
    """`(status, error_type)` of a request the endpoint refused before any
    stream started — a typed reason, in the shape the store's errors use."""
    return response.status_code, response.json()["detail"]["error_type"]


class TestARunIsRecordedOnlyByTheStreamItBelongsTo:
    """A run is one Device's, on one agent path. The ReAct stream may record
    into it only when it is that Device's ReAct stream — the device is
    identified the way the no-`run_id` path identifies it, by `pairing_code`.
    Nothing is recorded on a refusal."""

    def test_without_a_device_the_stream_cannot_say_whose_run_it_is(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client)

        response = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": run_id},
        )

        assert _refusal(response) == (400, "run_needs_device")
        assert store.get(run_id).status == "pending"
        assert _log(store, run_id) == []

    def test_another_devices_run_is_refused_whatever_the_case_of_the_code(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client)  # DEVICE's run

        response = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": run_id, "pairing_code": " EF34GH "},
        )

        assert _refusal(response) == (409, "run_device_mismatch")
        assert _log(store, run_id) == []

    def test_the_same_device_in_any_case_is_its_own(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client)

        status, body = _stream(client, run_id=run_id, pairing_code=" ab12cd ")

        assert status == 200
        assert [f["type"] for f in _frames(body)] == HEALTHY
        assert store.get(run_id).status == "completed"

    def test_a_claude_runs_log_is_not_this_react_streams_to_write(self, client, no_admin_key, store, leaky_tool):
        run_id = _open(client, agent_path="claude")

        response = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": run_id, "pairing_code": DEVICE},
        )

        assert _refusal(response) == (409, "run_agent_path_mismatch")
        assert store.get(run_id).status == "pending"

    def test_every_refusal_before_the_stream_carries_a_typed_reason(self, client, no_admin_key, store, leaky_tool):
        taken = _open(client)
        _stream(client, run_id=taken)

        unknown = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": "no-such-run", "pairing_code": DEVICE},
        )
        recorded_already = client.post(
            "/project/ai/agent-stream",
            json={"message": "show the service key", "max_steps": 4, "run_id": taken, "pairing_code": DEVICE},
        )

        assert _refusal(unknown) == (404, "run_not_found")
        assert _refusal(recorded_already) == (409, "run_not_pending")
        for response in (unknown, recorded_already):
            detail = response.json()["detail"]
            assert set(detail) == {"error_type", "error"} and detail["error"]  # machine-readable, and readable


class TestTheStoreFailingDoesNotTakeTheStreamDown:
    """The run is a record of the stream; the stream is the user's. When the
    store stops taking events the phone gets exactly the frames it would have
    got, and the run is left for the next start to end."""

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
        [warning] = warnings
        exc_type, exc, _traceback = warning["kwargs"]["exc_info"]  # raised in the thread; carried back
        assert exc_type is sqlite3.OperationalError and "database is locked" in str(exc)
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


class TestTheStoreStaysOffTheEventLoop:
    """Every write for a run happens in a worker thread. The loop the phone's
    other requests share must not wait for the store's lock."""

    def test_the_loop_keeps_ticking_while_the_store_is_locked(self, live_client, fresh_data_dir, leaky_tool):
        import asyncio
        import sqlite3
        import threading
        import time

        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))
        run_id = _open(live_client)

        ticks: list[float] = []

        async def ticker():
            loop = asyncio.get_running_loop()
            while True:
                ticks.append(loop.time())
                await asyncio.sleep(0.01)

        async def start_ticker():
            return asyncio.get_running_loop().create_task(ticker())

        # `live_client` is context-managed: its requests run on this one loop.
        ticking = live_client.portal.call(start_ticker)

        held = threading.Event()

        def hold_the_write_lock():
            conn = sqlite3.connect(fresh_data_dir / "jarvis.db", timeout=30)
            conn.execute("BEGIN IMMEDIATE")
            held.set()
            time.sleep(1.5)
            conn.rollback()
            conn.close()

        threading.Thread(target=hold_the_write_lock).start()
        assert held.wait(timeout=5)

        try:
            status, body = _stream(live_client, run_id=run_id)
        finally:
            live_client.portal.call(ticking.cancel)

        assert status == 200
        assert [f["type"] for f in _frames(body)] == HEALTHY
        assert DONE in body
        assert store.get(run_id).status == "completed"  # the writes waited for the lock, and landed
        gaps = [later - earlier for earlier, later in zip(ticks, ticks[1:])]
        assert len(gaps) > 50  # the ticker ran throughout
        assert max(gaps) < 0.5  # the lock was held for 1.5 s; a blocked loop would show it

    async def test_a_phone_that_hangs_up_mid_stream_still_ends_the_run(self, no_admin_key, fresh_data_dir, leaky_tool):
        """Cancelling the request is how the server sees a phone that went
        away: the generator is abandoned and closed when it is collected. No
        `await` is reliable from there, so the one store step that ends the
        run is handed to a worker thread. Where exactly the stream was
        interrupted is not the point; that the run is ended, and says why,
        is."""
        import asyncio
        import gc

        from jarvis.main import app

        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))

        async def hang_up() -> list[tuple[str, dict]]:
            run_id = store.create("ab12cd", workspace=WORKSPACE, intent="show the service key").id
            sent_bodies: list[int] = []
            phone_is_gone = asyncio.Event()
            delivered = False

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": json.dumps({
                        "message": "show the service key", "max_steps": 4, "run_id": run_id,
                        "pairing_code": DEVICE,
                    }).encode(), "more_body": False}
                await asyncio.Event().wait()  # never a disconnect: the phone is "there" until cancelled

            async def send(message):
                if message["type"] == "http.response.body":
                    sent_bodies.append(1)
                    if len(sent_bodies) == 3:  # after `run` and `session`: the phone goes away
                        phone_is_gone.set()
                        await asyncio.Event().wait()  # never answers

            request = asyncio.create_task(app(_asgi_scope("/project/ai/agent-stream"), receive, send))
            await asyncio.wait_for(phone_is_gone.wait(), timeout=10)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request

            # Abandoned, the generator is closed when it is collected — that is
            # when its `finally` runs, as on a real server.
            del request
            gc.collect()
            for _ in range(20):
                await asyncio.sleep(0)

            for _ in range(200):  # the worker thread lands the abandon shortly after
                if store.get(run_id).status == "failed":
                    break
                await asyncio.sleep(0.01)

            run = store.get(run_id)
            assert (run.status, run.finished_at is not None) == ("failed", True)
            return [(e.type, e.payload) for e in store.events(run_id)]

        # Anything the loop would otherwise only log — a generator that
        # "ignored GeneratorExit", a task whose exception was never retrieved.
        reported: list[dict] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: reported.append(context))

        log = await hang_up()
        assert log[0] == ("status", {"status": "running"})
        assert log[-2:] == [
            ("step", {"kind": "error", "content": "Stream closed before the run finished"}),
            ("status", {"status": "failed", "reason": "stream_closed"}),
        ]

        gc.collect()  # any task that ended with an error is gone by now
        await asyncio.sleep(0.1)
        assert reported == []  # closed cleanly: nothing was left for the loop to log

    async def test_a_write_in_flight_when_the_phone_went_away_lands_after_the_run_ended(
        self, no_admin_key, fresh_data_dir, leaky_tool, monkeypatch, warnings, loop_reports
    ):
        """The step's write is in a worker thread when the request is
        cancelled; the thread outlives the coroutine that awaited it. Forced
        here, not raced: the write is held until the run has been ended, then
        let go — and finds the log closed. The stream that would have said so
        is gone, so the thread that was refused says it: a record that stops
        silently is worse than one that says it stopped."""
        import asyncio
        import threading

        from jarvis.main import app

        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))
        run_id = store.create("ab12cd", workspace=WORKSPACE, intent="show the service key").id
        loop = asyncio.get_running_loop()
        write_in_flight = asyncio.Event()
        let_the_write_go = threading.Event()
        real_append = RunRepository.append_event

        def append_held(self, run_id_, event_type, payload, **kwargs):
            if event_type == "tool_call" and run_id_ == run_id:
                loop.call_soon_threadsafe(write_in_flight.set)
                let_the_write_go.wait(timeout=10)
            return real_append(self, run_id_, event_type, payload, **kwargs)

        monkeypatch.setattr(RunRepository, "append_event", append_held)

        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": json.dumps({
                    "message": "show the service key", "max_steps": 4, "run_id": run_id,
                    "pairing_code": DEVICE,
                }).encode(), "more_body": False}
            await asyncio.Event().wait()  # never a disconnect: the phone is "there" until cancelled

        async def send(message):
            pass  # the phone takes everything it is sent

        request = asyncio.create_task(app(_asgi_scope("/project/ai/agent-stream"), receive, send))
        await asyncio.wait_for(write_in_flight.wait(), timeout=10)  # the tool call's write is now held
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

        for _ in range(200):  # the worker thread lands the abandon
            if store.get(run_id).status == "failed":
                break
            await asyncio.sleep(0.01)
        assert store.get(run_id).status == "failed"

        let_the_write_go.set()  # the orphaned write goes ahead — after the run ended
        for _ in range(200):  # and is refused in its own time
            if warnings:
                break
            await asyncio.sleep(0.01)

        log = [(e.type, e.payload) for e in store.events(run_id)]
        assert log[-2:] == ENDED_BY_THE_HANG_UP
        [warning] = warnings  # said once, by the thread that was refused
        assert warning["args"][1] == run_id
        exc_type, exc, _traceback = warning["kwargs"]["exc_info"]
        assert exc_type is RunEndedError  # raised in the thread; carried with its traceback
        assert loop_reports == []  # and nothing of it reached the stream, or the loop

    async def test_a_phone_that_hangs_up_while_the_run_is_being_claimed_still_ends_the_run(
        self, no_admin_key, fresh_data_dir, leaky_tool, monkeypatch, warnings, loop_reports
    ):
        """The claim — the write that makes the run `running` — is in a worker
        thread when the request is cancelled. The thread outlives the
        coroutine that awaited it, so the claim lands on a stream that is
        gone: nobody is left on the loop to end the run, so the thread that
        landed it does. Held until after the cancel, then let go."""
        import threading

        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))
        run_id = store.create("ab12cd", workspace=WORKSPACE, intent="show the service key").id
        loop = asyncio.get_running_loop()
        claim_in_flight = asyncio.Event()
        let_the_claim_land = threading.Event()
        real_start = RunRepository.start

        def start_held(self, run_id_, **kwargs):
            loop.call_soon_threadsafe(claim_in_flight.set)
            let_the_claim_land.wait(timeout=10)
            return real_start(self, run_id_, **kwargs)

        monkeypatch.setattr(RunRepository, "start", start_held)

        await _stream_then_hang_up(_request_body(run_id), claim_in_flight)
        assert store.get(run_id).status == "pending"  # gone, with the claim still in flight

        let_the_claim_land.set()  # the claim lands now, on a stream that no longer exists
        await _ended_as_failed(store, run_id)

        assert [(e.type, e.payload) for e in store.events(run_id)] == [
            ("status", {"status": "running"}), *ENDED_BY_THE_HANG_UP,
        ]
        assert warnings == []  # nothing was refused: the claim landed and was ended for it
        await asyncio.sleep(0.05)
        assert loop_reports == []

    async def test_a_claim_that_landed_unheard_still_ends_the_run(
        self, no_admin_key, fresh_data_dir, leaky_tool, monkeypatch, warnings, loop_reports
    ):
        """The other side of the same instant: the thread has landed the claim
        and finished, and the stream is cancelled before the loop resumes it
        to hear the result. The hand-off itself is what is held here, so the
        run is `running` in the store while nobody on the loop knows it."""
        store = RunRepository(Database(fresh_data_dir / "jarvis.db"))
        run_id = store.create("ab12cd", workspace=WORKSPACE, intent="show the service key").id
        claim_has_landed = asyncio.Event()
        real_to_thread = asyncio.to_thread

        async def hold_the_hand_off(func, /, *args, **kwargs):
            outcome = await real_to_thread(func, *args, **kwargs)
            if outcome is True:  # the claim: landed in its thread, and not yet delivered
                claim_has_landed.set()
                await asyncio.Event().wait()  # never delivered: the phone goes away first
            return outcome

        monkeypatch.setattr(asyncio, "to_thread", hold_the_hand_off)

        await _stream_then_hang_up(_request_body(run_id), claim_has_landed)
        assert store.get(run_id).status == "running"  # in the store, with its stream already gone

        await _ended_as_failed(store, run_id)

        assert [(e.type, e.payload) for e in store.events(run_id)] == [
            ("status", {"status": "running"}), *ENDED_BY_THE_HANG_UP,
        ]
        assert warnings == []
        await asyncio.sleep(0.05)
        assert loop_reports == []


def _request_body(run_id: str) -> dict:
    return {"message": "show the service key", "max_steps": 4, "run_id": run_id, "pairing_code": DEVICE}


#: How a run ends when its stream goes away: a readable note, then the status
#: with the typed reason — the same whichever thread writes it.
ENDED_BY_THE_HANG_UP = [
    ("step", {"kind": "error", "content": "Stream closed before the run finished"}),
    ("status", {"status": "failed", "reason": "stream_closed"}),
]


async def _stream_then_hang_up(body: dict, held: asyncio.Event) -> None:
    """Stream `body` through the raw ASGI app until the test's own hook sets
    `held` — its write is where it wants it — then cancel the request, as the
    server does when the phone goes away. Returns once the request is over."""
    from jarvis.main import app

    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}
        await asyncio.Event().wait()  # never a disconnect: the phone is "there" until cancelled

    async def send(message):
        pass  # the phone takes everything it is sent

    request = asyncio.create_task(app(_asgi_scope("/project/ai/agent-stream"), receive, send))
    try:
        await asyncio.wait_for(held.wait(), timeout=10)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        if not request.done():  # the hook never fired: do not leave the stream running
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)


async def _ended_as_failed(store, run_id: str):
    """The run once a worker thread has ended it — shortly, or never."""
    for _ in range(200):
        if store.get(run_id).status == "failed":
            break
        await asyncio.sleep(0.01)
    run = store.get(run_id)
    assert (run.status, run.finished_at is not None) == ("failed", True)
    return run

def _asgi_scope(path: str) -> dict:
    """What a server hands the app for a JSON POST (the shape the test client
    builds), without going through a server."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"host", b"testserver")],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "extensions": {"http.response.debug": {}},
    }
