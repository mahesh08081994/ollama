"""Runs and approvals — the API behind the Start buttons and the gates."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .. import db, events, queue
from ..agents.sources import REGISTRY, active_sources
from ..config import get_settings
from ..models import ApprovalDecision, StartRunRequest
from ..pipelines.base import active_run, create_run, request_cancel
from .deps import UserId, stringify

log = logging.getLogger(__name__)
router = APIRouter(tags=["runs"])

PIPELINES = ("discover", "resume", "apply")


@router.post("/runs")
async def start_run(body: StartRunRequest, user_id: UserId) -> dict[str, Any]:
    """Start a pipeline. This is what a Start button calls.

    One run per section at a time: pressing Start while a run is live returns
    the live one rather than starting a competing second.
    """
    if body.pipeline not in PIPELINES:
        raise HTTPException(status_code=400, detail=f"unknown pipeline {body.pipeline}")

    existing = await active_run(user_id, body.pipeline)
    if existing is not None:
        return {
            "run_id": str(existing["id"]),
            "status": existing["status"],
            "phase": existing["phase"],
            "already_running": True,
        }

    if body.pipeline == "discover":
        sources, skipped = active_sources(get_settings())
        if not sources:
            raise HTTPException(
                status_code=400,
                detail=(
                    "No job sources are configured. Set COMPANY_BOARDS (e.g. "
                    "'greenhouse:stripe,lever:netflix') or add credentials for "
                    "Adzuna, Jooble or USAJobs. Skipped: "
                    + "; ".join(f"{name} ({reason})" for name, reason in skipped)
                ),
            )

    run_id = await create_run(user_id, body.pipeline, body.params)
    await events.emit(run_id, "Queued", level="info")
    return {"run_id": run_id, "status": "queued", "already_running": False}


@router.get("/runs")
async def list_runs(
    user_id: UserId, pipeline: str | None = None, limit: int = 25
) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT id, pipeline, status, phase, progress, error, tokens_in,
               tokens_out, result, created_at, started_at, finished_at
        FROM runs
        WHERE user_id = $1 AND ($2::text IS NULL OR pipeline = $2)
        ORDER BY created_at DESC
        LIMIT $3
        """,
        user_id,
        pipeline,
        max(1, min(100, limit)),
    )
    return {"runs": [stringify(dict(row)) for row in rows]}


@router.get("/runs/active")
async def active_runs(user_id: UserId) -> dict[str, Any]:
    """What each section is doing right now — drives the three Start buttons."""
    out: dict[str, Any] = {}
    for pipeline in PIPELINES:
        current = await active_run(user_id, pipeline)
        out[pipeline] = stringify(current) if current else None
    return out


@router.get("/runs/{run_id}")
async def get_run(run_id: str, user_id: UserId) -> dict[str, Any]:
    row = await db.fetchrow(
        """
        SELECT id, pipeline, status, phase, progress, params, state, result,
               error, tokens_in, tokens_out, cancel_requested, created_at,
               started_at, finished_at
        FROM runs WHERE id = $1 AND user_id = $2
        """,
        run_id,
        user_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="run not found")
    run = stringify(dict(row))

    approval = await db.fetchrow(
        """
        SELECT id, subject_type, subject_id, summary, payload, status, created_at
        FROM approvals
        WHERE run_id = $1 AND status = 'pending'
        ORDER BY created_at DESC LIMIT 1
        """,
        run_id,
    )
    run["pending_approval"] = stringify(dict(approval)) if approval else None
    return run


@router.post("/runs/{run_id}/stop")
async def stop_run(run_id: str, user_id: UserId) -> dict[str, Any]:
    """Request a clean stop. The run halts at its next checkpoint."""
    row = await db.fetchrow(
        "SELECT status FROM runs WHERE id = $1 AND user_id = $2", run_id, user_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="run not found")
    if row["status"] in ("done", "failed", "cancelled"):
        return {"status": row["status"], "changed": False}
    await request_cancel(run_id)
    await events.emit(run_id, "Stop requested", level="warn")
    updated = await db.fetchval("SELECT status FROM runs WHERE id = $1", run_id)
    return {"status": updated, "changed": True}


@router.get("/runs/{run_id}/events")
async def run_events(run_id: str, user_id: UserId, after: int = 0) -> dict[str, Any]:
    """Poll the progress log. The SSE stream below is the live version."""
    owner = await db.fetchval(
        "SELECT user_id FROM runs WHERE id = $1", run_id
    )
    if owner is None or str(owner) != user_id:
        raise HTTPException(status_code=404, detail="run not found")
    return {"events": await events.tail(run_id, after_id=after, limit=500)}


@router.get("/runs/{run_id}/stream")
async def stream_run(
    run_id: str, user_id: UserId, request: Request, after: int = 0
) -> StreamingResponse:
    """Server-sent events: the live agent log the UI shows under Start.

    Tails run_events from Postgres, so it works across replicas and picks up
    where the browser left off after a reconnect (`after`).
    """
    owner = await db.fetchval("SELECT user_id FROM runs WHERE id = $1", run_id)
    if owner is None or str(owner) != user_id:
        raise HTTPException(status_code=404, detail="run not found")

    async def generate():
        cursor = after
        idle_ticks = 0
        terminal = {"done", "failed", "cancelled"}
        while True:
            if await request.is_disconnected():
                return
            try:
                batch = await events.tail(run_id, after_id=cursor, limit=200)
            except Exception:  # noqa: BLE001 - keep the stream alive
                log.exception("event tail failed for run %s", run_id)
                await asyncio.sleep(2.0)
                continue

            if batch:
                idle_ticks = 0
                for event in batch:
                    cursor = max(cursor, int(event["id"]))
                    yield f"event: log\ndata: {json.dumps(event)}\n\n"

            row = await db.fetchrow(
                "SELECT status, phase, progress FROM runs WHERE id = $1", run_id
            )
            if row is not None:
                state = {
                    "status": row["status"],
                    "phase": row["phase"],
                    "progress": float(row["progress"] or 0),
                }
                yield f"event: state\ndata: {json.dumps(state)}\n\n"
                if row["status"] in terminal:
                    # Drain anything written between the last tail and now.
                    for event in await events.tail(run_id, after_id=cursor, limit=200):
                        yield f"event: log\ndata: {json.dumps(event)}\n\n"
                    yield f"event: end\ndata: {json.dumps(state)}\n\n"
                    return
                if row["status"] == "awaiting_approval":
                    yield f"event: approval\ndata: {json.dumps(state)}\n\n"
                    return

            if not batch:
                idle_ticks += 1
                # A comment line keeps proxies from closing an idle stream.
                if idle_ticks % 10 == 0:
                    yield ": keep-alive\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- approvals --------------------------------------------------------------


@router.get("/approvals")
async def list_approvals(
    user_id: UserId, status_filter: str = "pending"
) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT id, run_id, subject_type, subject_id, summary, payload, status,
               decision_note, created_at, decided_at
        FROM approvals
        WHERE user_id = $1 AND ($2 = 'all' OR status = $2)
        ORDER BY created_at DESC LIMIT 50
        """,
        user_id,
        status_filter,
    )
    return {"approvals": [stringify(dict(row)) for row in rows]}


@router.post("/approvals/{approval_id}/decide")
async def decide_approval(
    approval_id: str, body: ApprovalDecision, user_id: UserId
) -> dict[str, Any]:
    """Record the decision and wake the parked run.

    The user's selection is written into the approval payload so the worker
    sees exactly what was agreed — the run resumes from the record, not from
    anything held in memory.
    """
    row = await db.fetchrow(
        """
        SELECT id, run_id, subject_type, status, payload
        FROM approvals WHERE id = $1 AND user_id = $2
        """,
        approval_id,
        user_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="approval not found")
    if row["status"] != "pending":
        raise HTTPException(
            status_code=409, detail=f"already {row['status']}"
        )

    payload = dict(row["payload"] or {})
    payload["selected_ids"] = body.selected_ids

    await db.execute(
        """
        UPDATE approvals
        SET status = $2, decision_note = $3, payload = $4, decided_at = now()
        WHERE id = $1
        """,
        approval_id,
        body.decision,
        body.note[:2000],
        payload,
    )

    run_id = str(row["run_id"]) if row["run_id"] else None
    if run_id:
        await db.execute(
            "UPDATE runs SET status = 'queued', cancel_requested = FALSE WHERE id = $1",
            run_id,
        )
        pipeline = await db.fetchval(
            "SELECT pipeline FROM runs WHERE id = $1", run_id
        )
        await queue.enqueue(
            run_id,
            f"pipeline:{pipeline}",
            {"stage": "resume_after_approval", "approval_id": approval_id},
        )
        await events.emit(
            run_id,
            f"You {body.decision} this"
            + (
                f" ({len(body.selected_ids)} selected)"
                if body.selected_ids
                else ""
            ),
            level="result",
        )

    return {
        "approval_id": approval_id,
        "decision": body.decision,
        "run_id": run_id,
        "selected": len(body.selected_ids),
    }


@router.get("/sources")
async def list_sources(user_id: UserId) -> dict[str, Any]:
    """Which job sources will run, and why the others will not."""
    settings = get_settings()
    runnable, skipped = active_sources(settings)
    runnable_names = {source.name for source in runnable}
    reasons = dict(skipped)
    return {
        "sources": [
            {
                "name": source.name,
                "label": source.label,
                "enabled": source.name in runnable_names,
                "reason": reasons.get(source.name, ""),
                "board_driven": source.board_driven,
                "requires": list(source.requires),
                "notes": source.notes,
            }
            for source in REGISTRY.values()
        ],
        "company_boards": settings.company_boards,
    }
