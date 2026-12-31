"""
Coding runs as the phone reaches them (issue #30): open one, list a Device's
or a workspace's, reopen one with its events.

These routes take `device_id` the way the sibling agent routes do — from the
request, as a public identifier. They are not yet guarded by a Phone session
(#28 adds that dependency everywhere); until then the global middleware is
what stands in front of them, and the Admin key when one is configured.

There is deliberately no way to record an approval or a receipt over HTTP
here. An Approval is the user's decision on a Proposal; an endpoint anyone
could call would make "approved" mean nothing. Both are written by the agent
paths, server-side, once that decision can be authorized.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from jarvis.storage.columns import decode_timestamp, encode_timestamp
from jarvis.storage.database import default_database
from jarvis.storage.runs import AgentPath, Run, RunRepository

router = APIRouter()

__all__ = ["RunCreateRequest", "router"]


class RunCreateRequest(BaseModel):
    device_id: str = Field(min_length=1, max_length=64)
    workspace: str = Field(min_length=1, max_length=1024)
    intent: str = Field(min_length=1, max_length=4000)
    base_revision: Optional[str] = Field(default=None, max_length=128)
    agent_path: AgentPath = "react"
    provider: Optional[str] = Field(default=None, max_length=100)
    model: Optional[str] = Field(default=None, max_length=200)


def _runs() -> RunRepository:
    """The run store for the configured data dir, resolved per request so a
    changed `JARVIS_DATA_DIR` takes effect without a reload."""
    return RunRepository(default_database())


# ── The listing cursor ──────────────────────────────────────────────────────
# Where the previous page ended: its last run's (created_at, id). Encoded so
# the phone can paste it into the next request as it is — the base64url
# alphabet has no character a query string treats specially, where a
# timestamp's `+` would arrive as a space.

_CURSOR_SEPARATOR = "~"
_MAX_CURSOR_CHARS = 200


def _encode_cursor(run: Run) -> str:
    stamp = encode_timestamp(run.created_at)
    return base64.urlsafe_b64encode(f"{stamp}{_CURSOR_SEPARATOR}{run.id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str] | None:
    """The cursor as `(created_at, id)`; None if it is not one of ours."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, separator, run_id = base64.urlsafe_b64decode(padded.encode()).decode("utf-8").partition(
            _CURSOR_SEPARATOR
        )
        if not separator or not run_id:
            return None
        return decode_timestamp(stamp), run_id
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None


def _before(cursor: Optional[str]) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    before = _decode_cursor(cursor)
    if before is None:
        raise HTTPException(status_code=400, detail="cursor is not one this server issued; start again without it")
    return before


@router.post("/runs", status_code=201)
async def open_run(request: RunCreateRequest) -> dict:
    """Open a Run: `pending`, bound to the Device and the workspace, until a
    stream records into it (`POST /project/ai/agent-stream` with `run_id`)."""
    run = await asyncio.to_thread(
        _runs().create,
        request.device_id,
        workspace=request.workspace,
        intent=request.intent,
        agent_path=request.agent_path,
        base_revision=request.base_revision,
        provider=request.provider,
        model=request.model,
    )
    return run.to_dict()


@router.get("/runs")
async def list_runs(
    device_id: Optional[str] = Query(default=None, max_length=64),
    workspace: Optional[str] = Query(default=None, max_length=1024),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: Optional[str] = Query(default=None, max_length=_MAX_CURSOR_CHARS),
) -> dict:
    """Runs, newest first. Filter by Device and/or workspace; page with the
    `next_cursor` of the previous page, until it is null."""
    before = _before(cursor)
    runs = await asyncio.to_thread(
        _runs().list_runs,
        device_id=device_id or None,
        workspace=workspace or None,
        limit=limit + 1,  # one more, to learn whether a page follows
        before=before,
    )
    page = runs[:limit]
    return {
        "runs": [run.to_dict() for run in page],
        "next_cursor": _encode_cursor(page[-1]) if len(runs) > limit else None,
    }


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str,
    after_seq: int = Query(default=0, ge=0, le=2**63 - 1),  # what a SQLite INTEGER can hold
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    """Reopen a Run: its record with its events after `after_seq`, and its
    approvals and receipts. Page the log with `next_after_seq`, until null."""
    run, events, approvals, receipts = await asyncio.to_thread(_detail, run_id, after_seq, limit)
    if run is None:
        raise HTTPException(status_code=404, detail="No such run")
    page = events[:limit]
    return {
        "run": run.to_dict(),
        "events": [event.to_dict() for event in page],
        "approvals": [approval.to_dict() for approval in approvals],
        "receipts": [receipt.to_dict() for receipt in receipts],
        "next_after_seq": page[-1].seq if len(events) > limit else None,
    }


def _detail(run_id: str, after_seq: int, limit: int):
    """Everything `get_run` answers with, read in one go off the loop."""
    runs = _runs()
    return (
        runs.get(run_id),
        runs.events(run_id, after_seq=after_seq, limit=limit + 1),  # one more, for `next_after_seq`
        runs.approvals(run_id),
        runs.receipts(run_id),
    )
