"""
Streaming agentic AI endpoint for mobile.

Exposes the ReAct agent loop via Server-Sent Events with typed events
for real-time tool-calling feedback on the mobile app.

Automatically detects complex tasks and routes them through the multi-model
pipeline (understand → plan → implement) for better results.

Given a `run_id` (a Run opened with `POST /api/v1/runs`), the stream records
what it shows into that run's event log and opens with one additive `run`
frame. Every other frame is the same with or without a run (#30).
"""

import asyncio
import sqlite3
import threading
from typing import Any, AsyncIterator, Literal, NoReturn

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from .models import AgentStreamRequest
from jarvis.api.sse import sse_frame
from jarvis.core.identifiers import normalize_device_id
from jarvis.core.logging import get_logger
from jarvis.core.exceptions import (
    LLMConnectionError,
    LLMError,
    ToolExecutionError,
    ToolTimeoutError,
    AgentError,
)
from jarvis.storage.database import default_database
from jarvis.storage.runs import (
    AgentPath,
    FinishedStatus,
    Run,
    RunEndedError,
    RunRepository,
    RunStatus,
    UnknownRunError,
)

router = APIRouter()
logger = get_logger("jarvis.api.mobile.agent_stream")

# Timeout floor / ceiling for the entire agent loop (in seconds). The
# actual budget is DERIVED from max_steps so it is mathematically
# sufficient: a fixed 120s cap killed 8-step tasks after doing real work.
MIN_AGENT_TIMEOUT = 120
MAX_AGENT_TIMEOUT = 600
# Per-step allowance: tool timeout + LLM turn overhead.
STEP_OVERHEAD_S = 20


def _agent_timeout_budget(max_steps: int, step_timeout: int) -> int:
    return max(MIN_AGENT_TIMEOUT, min(MAX_AGENT_TIMEOUT, 60 + max_steps * (step_timeout + STEP_OVERHEAD_S)))


# ── Recording a stream into a Run ───────────────────────────────────────────
# What the phone sees is the log, minus its transport frames (`session`,
# `done`, `run`). A tool call and its result keep their names as event types;
# everything the agent said is a `step`, told apart by `kind` — reasoning, an
# answer, a phase, a failure. The wire name `token` is the agent's final
# answer, so that is what the log calls it.

_STEP_EVENTS: dict[str, tuple[str, str | None]] = {
    # frame type      -> (event type, kind)
    "thinking": ("step", "thinking"),
    "token": ("step", "final_answer"),
    "error": ("step", "error"),
    "pipeline_start": ("step", "pipeline_start"),
    "phase_start": ("step", "phase_start"),
    "phase_result": ("step", "phase_result"),
    "tool_call": ("tool_call", None),
    "tool_result": ("tool_result", None),
}


def _as_event(frame: dict[str, Any]) -> tuple[str, str | None, dict[str, Any]]:
    """The event a frame is recorded as — `(event type, kind, payload)` — or
    `(None, None, None)` for a transport frame."""
    mapped = _STEP_EVENTS.get(frame["type"])
    if mapped is None:
        return None, None, None
    event_type, kind = mapped
    body = {key: value for key, value in frame.items() if key != "type"}
    if kind is not None:
        body = {"kind": kind, **body}
    return event_type, kind, body


#: What `_StepLog.start` came back with.
Claim = Literal["claimed", "taken", "unavailable"]

#: How the store says no to a write for a run: it is locked or failing, the
#: run is gone, or its log is closed. None of these is the stream's problem.
_STORE_REFUSED = (sqlite3.Error, UnknownRunError, RunEndedError)


class _StepLog:
    """
    What the stream shows, written into one Run's event log — or nowhere.

    Every frame goes through `frame()`: a step is recorded before it is
    sent, so the log and the stream cannot disagree about what happened.
    Without a run (`nowhere`) every method does nothing but build the frame,
    so the stream needs no `if run` at its call sites.

    It writes only a run it started. `start` is what claims the run, and a
    `_StepLog` whose `start` came back `taken` — another stream got there
    first — records nothing and finishes nothing: the log belongs to whoever
    won.

    The stream is the user's; the record is the server's to lose. A store
    that refuses a write — locked, gone, the run pruned underneath — costs
    the record, never the stream: one warning is logged, this log becomes a
    bystander for the rest of the stream, and the frames go on unchanged.
    The run is then ended by the next start (`fail_interrupted`), not by a
    store that is failing.

    Every write happens in a worker thread, which outlives the stream when
    the stream is cancelled mid-write — so the thread is where a write says
    what became of it, and a claim that lands on a stream already gone ends
    the run itself. Between `_started`, set by the thread that lands the
    claim, and `_gone`, set by `abandon_in_background` before it reads
    `_started`, a cancel at any instant of the claim finds one of them.
    """

    def __init__(self, runs: RunRepository | None, run_id: str | None = None) -> None:
        self._runs = runs
        self._run_id = run_id
        self._started = False
        self._store_failed = False
        self._last_kind: str | None = None  # `kind` of the last step recorded
        self._gone = threading.Event()

    @classmethod
    def nowhere(cls) -> "_StepLog":
        return cls(None)

    @classmethod
    def for_run(cls, run_id: str) -> "_StepLog":
        return cls(RunRepository(default_database()), run_id)

    async def frame(self, payload: dict[str, Any]) -> str:
        """Record `payload` if it is a step of this stream's run, and return
        its SSE frame either way."""
        event_type, kind, body = _as_event(payload)
        if event_type is not None and self._started:
            if await self._store(self._runs.append_event, event_type, body) is not None and kind is not None:
                self._last_kind = kind
        return sse_frame(payload)

    async def start(self, *, provider: str | None, model: str | None) -> Claim:
        """Claim the run: the one atomic step out of `pending`.

        `claimed` — this stream owns the log. `taken` — another stream does;
        nothing is recorded. `unavailable` — the store refused; nothing is
        recorded, and that is the store's failure, not the run's.

        That this stream owns the log is recorded by the thread that landed
        the claim, not here: a stream cancelled while the claim was in flight
        never gets back here.
        """
        claimed = await self._store(self._runs.start, provider=provider, model=model, claims_the_run=True)
        if claimed is True:
            return "claimed"
        return "unavailable" if self._store_failed else "taken"

    async def record(self) -> dict[str, Any] | None:
        """The run as stored, for the `run` frame; None if the store will not
        say — and then there is nothing to record into."""
        run = await self._store(self._runs.get)
        if run is None:
            self._started = False
            return None
        return run.to_dict()

    async def complete(self) -> None:
        """The stream reached its `done` frame: the run ended as it did."""
        if self._started:
            status: FinishedStatus = "failed" if self._last_kind == "error" else "completed"
            await self._store(self._runs.finish, status)

    async def abandon(self) -> None:
        """The stream ended without a `done` frame — the loop raised, timed
        out, or the phone went away. One step in the store ends the run and
        says why, or finds it already ended."""
        if self._started:
            await self._store(self._runs.abandon, reason="stream_closed", note=self._abandon_note())

    def abandon_in_background(self) -> None:
        """
        `abandon`, for a generator that is being cancelled or closed: no
        `await` is allowed from there, so a worker thread takes the one store
        step. This log is a bystander from here on either way, which is what
        makes the `finally`'s own `abandon()` a no-op.

        The stream is marked gone before anything else, so a claim still in
        flight in its thread finds it — whether or not there is a run to end
        here. There is nothing to end when the claim has not landed; the
        thread that lands it ends the run itself.
        """
        self._gone.set()
        if not self._started:
            return
        note = self._abandon_note()
        self._started = False
        asyncio.get_running_loop().run_in_executor(None, self._abandon_unawaited, note)

    def _abandon_note(self) -> str | None:
        return None if self._last_kind == "error" else "Stream closed before the run finished"

    def _abandon_unawaited(self, note: str | None) -> None:
        try:
            self._runs.abandon(self._run_id, reason="stream_closed", note=note)
        except _STORE_REFUSED as e:
            logger.warning("Run %s: could not end it (%s)", self._run_id, e, exc_info=True)

    async def _store(self, operation, *args, claims_the_run: bool = False, **kwargs):
        """
        One store operation on this run, in a worker thread: the loop the
        phone's other requests share must not wait for the store's lock. Its
        result — or None when the store refused it, which is logged once and
        makes this log a bystander: a store that failed is not retried for
        the rest of the stream.

        `claims_the_run` marks the one write that moves the run to `running`.

        The thread hands a refusal back as a value rather than raising into
        a future: when the stream is cancelled mid-write nobody awaits that
        future, and an exception in it would only surface as loop noise. For
        the same reason the thread is where a refusal is logged and a claim
        is recorded: the `await` below is not resumed for a stream that is
        gone, and what it would say there would go unsaid.
        """

        def attempt():
            try:
                outcome = operation(self._run_id, *args, **kwargs)
            except _STORE_REFUSED as e:
                # Raised in this thread; its traceback travels with the exception.
                logger.warning(
                    "Run %s: stopped recording the stream (%s)", self._run_id, e,
                    exc_info=(type(e), e, e.__traceback__),
                )
                return e
            if claims_the_run and outcome is True:
                self._started = True  # the run is `running` from this line on
                if self._gone.is_set():  # ...and its stream was cancelled while it landed
                    # Nothing is left on the loop to end the run, so this thread does.
                    self._abandon_unawaited(self._abandon_note())
                    self._started = False
            return outcome

        outcome = await asyncio.to_thread(attempt)
        if isinstance(outcome, _STORE_REFUSED):
            self._store_failed = True
            self._started = False
            return None
        return outcome


#: Why a request with a `run_id` was refused before its stream started. The
#: machine-readable half of the refusal (`error_type`), beside `error`.
RunRefusal = Literal[
    "run_needs_device", "run_not_found", "run_device_mismatch", "run_agent_path_mismatch", "run_not_pending",
]


def _refuse(status: int, error_type: RunRefusal, error: str) -> NoReturn:
    raise HTTPException(status_code=status, detail={"error_type": error_type, "error": error})


#: What a run must be for this stream to record it, by name rather than as a
#: bare string: the vocabulary is the store's, and a typo in a string simply
#: never matches.
PENDING: RunStatus = "pending"
REACT: AgentPath = "react"


def _recordable_run(request: AgentStreamRequest) -> Run:
    """
    The run this request may record into — or an HTTP error before the
    stream starts, where it is still an HTTP error and not a frame, with a
    typed reason.

    A run is one Device's, on one agent path, and its log is written once.
    This stream is the ReAct path, and the Device it drives is the one its
    `pairing_code` names — the same way the no-`run_id` path finds it. So a
    `run_id` needs a `pairing_code` (400), the run must be that Device's and
    a ReAct run (409), and still waiting to be recorded (409).
    """
    device = normalize_device_id(request.pairing_code)
    if not device:
        _refuse(
            400, "run_needs_device",
            "A run belongs to one Device: send pairing_code (the Device id) with run_id.",
        )
    run = RunRepository(default_database()).get(request.run_id)
    if run is None:
        _refuse(404, "run_not_found", "No such run")
    if run.device_id != device:
        _refuse(
            409, "run_device_mismatch",
            f"Run {run.id} belongs to device {run.device_id}, not {device}",
        )
    if run.agent_path != REACT:
        _refuse(
            409, "run_agent_path_mismatch",
            f"Run {run.id} is a {run.agent_path} run; this stream records ReAct runs",
        )
    if run.status != PENDING:
        _refuse(409, "run_not_pending", f"Run {run.id} is already {run.status}; it is recorded once")
    return run


@router.post("/project/ai/agent-stream")
async def agent_stream(request: AgentStreamRequest):
    """
    Agentic AI with tool calling, streamed via SSE.

    Event types:
      - session: session_id assigned
      - thinking: agent is reasoning
      - tool_call: agent wants to use a tool
      - tool_result: tool execution result
      - token: streaming text chunk (final answer)
      - done: final assembled response (includes usage stats)
      - error: error occurred
      - run: (only with a run_id, and then first) the Run being recorded
    """
    # Validate request
    if not request.message or not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    if request.max_steps < 1 or request.max_steps > 30:
        raise HTTPException(status_code=400, detail="max_steps must be between 1 and 30")

    run = await asyncio.to_thread(_recordable_run, request) if request.run_id else None

    async def event_generator() -> AsyncIterator[str]:
        from jarvis.chat.history import get_or_create_session, get_session_history, add_messages
        from jarvis.llm.ai_service import get_streaming_llm_client
        from jarvis.llm.router import get_model_router
        from jarvis.agent.react_loop import ReactAgentLoop
        from jarvis.agent.pipeline import PipelineOrchestrator, should_use_pipeline
        from jarvis.tools.registry import tool_registry

        pairing_tokens = None
        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        steps = _StepLog.for_run(run.id) if run else _StepLog.nowhere()

        try:
            # Wrap the entire agent loop in a DERIVED timeout that can
            # actually accommodate max_steps tool rounds.
            from jarvis.config import get_settings
            settings = get_settings()
            budget = _agent_timeout_budget(
                request.max_steps, settings.agent_step_timeout
            )
            async with asyncio.timeout(budget):
                route = None
                if run is not None:
                    # Only the run path needs the route before the first frame: the `run`
                    # frame opens the stream, and it names what drives the run. The shared
                    # path keeps the order it had — the route after the session frame.
                    route = get_model_router().route(request.message, has_code_context=False)
                    claim = await steps.start(provider=route.provider, model=request.model or route.model)
                    if claim == "taken":
                        yield await steps.frame({"type": "error", "content": f"Run {run.id} is no longer waiting to start."})
                        yield "data: [DONE]\n\n"
                        return
                    if claim == "claimed":  # `unavailable`: the stream goes on, unrecorded
                        record = await steps.record()
                        if record is not None:
                            yield await steps.frame({"type": "run", "run_id": run.id, "run": record})

                sid = get_or_create_session(request.session_id)
                yield await steps.frame({"type": "session", "session_id": sid})

                history = get_session_history(sid, limit=20) if request.session_id else []

                if route is None:
                    router = get_model_router()
                    route = router.route(request.message, has_code_context=False)

                # A model the phone picked wins over the tier's default.
                llm = await get_streaming_llm_client(
                    preferred_provider="auto",
                    model=request.model or route.model,
                )
                if not llm:
                    yield await steps.frame({"type": "error", "content": "No AI provider available. Configure FreeLLM or Ollama in Settings."})
                    yield "data: [DONE]\n\n"
                    return

                context = {}
                if request.pairing_code:
                    context["pairing_code"] = request.pairing_code
                if request.workspace_root:
                    context["workspace_root"] = request.workspace_root

                # Set pairing context so paired_* tools can access the pairing code
                from jarvis.execution_context import set_pairing_context, clear_pairing_context
                from jarvis.security.policy import Capability
                all_caps = [c.value for c in Capability]
                if request.pairing_code:
                    pairing_tokens = set_pairing_context(
                        request.pairing_code,
                        capabilities=all_caps,
                        workspace_root=request.workspace_root,
                    )

                # Gather full workspace context (file tree + metadata)
                if request.workspace_root:
                    try:
                        from jarvis.tools.builtin.workspace_context import (
                            gather_workspace_context,
                            format_context_for_prompt,
                        )
                        ws_ctx = await gather_workspace_context(
                            request.workspace_root,
                            pairing_code=request.pairing_code,
                        )
                        if ws_ctx and not ws_ctx.get("error"):
                            context["folder_context"] = format_context_for_prompt(ws_ctx)
                        elif ws_ctx and ws_ctx.get("error"):
                            logger.warning(f"Workspace context gathering failed: {ws_ctx.get('error')}")
                            yield await steps.frame({"type": "thinking", "content": f"Note: Could not load full workspace context - {ws_ctx.get('error')}"})
                    except Exception as ctx_error:
                        logger.warning(f"Failed to gather workspace context: {ctx_error}")
                        yield await steps.frame({"type": "thinking", "content": "Note: Could not load full workspace context"})

                use_pipeline = should_use_pipeline(request.message)

                if use_pipeline:
                    # Multi-model pipeline: understand → plan → implement
                    yield await steps.frame({"type": "pipeline_start", "content": "Using multi-model pipeline: Understand → Plan → Implement"})

                    pipeline = PipelineOrchestrator(
                        llm_client=llm,
                        registry=tool_registry,
                        max_steps=request.max_steps,
                    )

                    final_answer = ""
                    pipeline_step = 0
                    async for step in pipeline.run(
                        request.message,
                        history=history,
                        context=context,
                    ):
                        # Track step counter for pipeline
                        if step.type in ("tool_call", "tool_result", "thinking"):
                            pipeline_step += 1

                        if step.type == "phase_start":
                            yield await steps.frame({"type": "phase_start", "phase": step.phase, "content": step.content})
                        elif step.type == "phase_result":
                            yield await steps.frame({"type": "phase_result", "phase": step.phase, "content": step.content, "model": step.model_used})
                        elif step.type == "thinking":
                            yield await steps.frame({"type": "thinking", "content": step.content, "phase": step.phase, "step": pipeline_step})
                        elif step.type == "tool_call":
                            yield await steps.frame({"type": "tool_call", "tool": step.tool_name, "args": step.tool_args, "phase": step.phase, "step": pipeline_step})
                        elif step.type == "tool_result":
                            result_preview = step.tool_result
                            if isinstance(result_preview, dict):
                                output = result_preview.get("output", "")
                                if isinstance(output, str) and len(output) > 2000:
                                    result_preview = {**result_preview, "output": output[:2000] + "... (truncated)"}
                            yield await steps.frame({"type": "tool_result", "tool": step.tool_name, "result": result_preview, "duration_ms": step.duration_ms, "phase": step.phase, "step": pipeline_step})
                        elif step.type == "final_answer":
                            final_answer = step.content
                            yield await steps.frame({"type": "token", "content": step.content})
                        elif step.type == "error":
                            yield await steps.frame({"type": "error", "content": step.content, "phase": step.phase})

                else:
                    # Simple agent loop for straightforward queries
                    agent = ReactAgentLoop(
                        llm_client=llm,
                        registry=tool_registry,
                        max_steps=request.max_steps,
                    )

                    final_answer = ""
                    async for step in agent.run(request.message, history=history, context=context):
                        if step.type == "thinking":
                            yield await steps.frame({"type": "thinking", "content": step.content, "step": step.step_number})
                        elif step.type == "tool_call":
                            yield await steps.frame({
                                "type": "tool_call",
                                "tool": step.tool_name,
                                "args": step.tool_args,
                                "step": step.step_number,
                            })
                        elif step.type == "tool_result":
                            result_preview = step.tool_result
                            if isinstance(result_preview, dict):
                                output = result_preview.get("output", "")
                                if isinstance(output, str) and len(output) > 2000:
                                    result_preview = {**result_preview, "output": output[:2000] + "... (truncated)"}
                            yield await steps.frame({
                                "type": "tool_result",
                                "tool": step.tool_name,
                                "result": result_preview,
                                "step": step.step_number,
                                "duration_ms": step.duration_ms,
                            })
                        elif step.type == "final_answer":
                            final_answer = step.content
                            yield await steps.frame({"type": "token", "content": step.content})
                        elif step.type == "error":
                            yield await steps.frame({"type": "error", "content": step.content})

                if final_answer:
                    add_messages(sid, [
                        {"role": "user", "content": request.message},
                        {"role": "assistant", "content": final_answer},
                    ])

                await steps.complete()
                yield await steps.frame({"type": "done", "content": final_answer, "usage": total_usage})
                yield "data: [DONE]\n\n"

        except (asyncio.CancelledError, GeneratorExit):
            # Being cancelled or closed — the phone hung up. No `await` from here on.
            steps.abandon_in_background()
            raise
        except asyncio.TimeoutError:
            logger.error("Agent loop timed out (derived budget exceeded)")
            yield await steps.frame({"type": "error", "content": "Request timed out. Please try a simpler task or fewer steps."})
            yield "data: [DONE]\n\n"
        except LLMConnectionError as e:
            logger.error(f"LLM connection error: {e}")
            yield await steps.frame({"type": "error", "content": f"Cannot connect to AI provider: {e.message}"})
            yield "data: [DONE]\n\n"
        except LLMError as e:
            logger.error(f"LLM error: {e}")
            yield await steps.frame({"type": "error", "content": f"AI provider error: {e.message}"})
            yield "data: [DONE]\n\n"
        except ToolTimeoutError as e:
            logger.error(f"Tool timeout: {e}")
            yield await steps.frame({"type": "error", "content": f"Tool '{e.tool_name}' timed out after {e.timeout}s"})
            yield "data: [DONE]\n\n"
        except ToolExecutionError as e:
            logger.error(f"Tool execution error: {e}")
            yield await steps.frame({"type": "error", "content": f"Tool error: {e.message}"})
            yield "data: [DONE]\n\n"
        except AgentError as e:
            logger.error(f"Agent error: {e}")
            yield await steps.frame({"type": "error", "content": f"Agent error: {e.message}"})
            yield "data: [DONE]\n\n"
        except ValidationError as e:
            logger.error(f"Validation error: {e}")
            yield await steps.frame({"type": "error", "content": f"Invalid request: {str(e)}"})
            yield "data: [DONE]\n\n"
        except Exception as e:
            logger.exception("Unexpected agent stream error")
            yield await steps.frame({"type": "error", "content": f"Unexpected error: {str(e)}"})
            yield "data: [DONE]\n\n"
        finally:
            await steps.abandon()
            if pairing_tokens:
                clear_pairing_context(pairing_tokens)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
