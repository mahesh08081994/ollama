"""Health, readiness and a status summary for the dashboard header."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter

from .. import db
from ..config import get_settings
from ..gateway import get_gateway
from ..gateway import budget as budget_module
from .deps import UserId

log = logging.getLogger(__name__)
router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness: the process is up. Never touches a dependency."""
    return {"status": "ok"}


@router.get("/readyz")
async def readyz() -> dict[str, Any]:
    """Readiness: the database answers. Container Apps gates traffic on this."""
    try:
        await db.fetchval("SELECT 1")
    except Exception as exc:  # noqa: BLE001
        return {"status": "degraded", "database": f"{type(exc).__name__}: {exc}"}
    return {"status": "ok", "database": "ok"}


@router.get("/status")
async def status(user_id: UserId) -> dict[str, Any]:
    """What the dashboard header shows: Claude mode, budget, counts."""
    settings = get_settings()
    budget = await budget_module.status(use_cache=False)

    counts = await db.fetchrow(
        """
        SELECT
            (SELECT count(*) FROM jobs WHERE user_id = $1) AS jobs,
            (SELECT count(*) FROM job_scores WHERE user_id = $1) AS scored,
            (SELECT count(*) FROM resumes WHERE user_id = $1) AS resume_versions,
            (SELECT count(*) FROM applications WHERE user_id = $1) AS applications,
            (SELECT count(*) FROM applications
              WHERE user_id = $1 AND status = 'submitted') AS submitted,
            (SELECT count(*) FROM approvals
              WHERE user_id = $1 AND status = 'pending') AS pending_approvals,
            (SELECT count(*) FROM chat_messages WHERE user_id = $1) AS chat_messages,
            (SELECT count(*) FROM chat_threads WHERE user_id = $1) AS chat_threads
        """,
        user_id,
    )

    master = await db.fetchrow(
        """
        SELECT id, version, ats->'score' AS ats_score, ats->'grade' AS ats_grade
        FROM resumes WHERE user_id = $1 AND is_master LIMIT 1
        """,
        user_id,
    )

    # The worker is inferred from the queue rather than a heartbeat: a pile of
    # pending tasks with nothing leased is the symptom worth surfacing.
    queue_state = await db.fetchrow(
        """
        SELECT
            count(*) FILTER (WHERE status = 'pending') AS pending,
            count(*) FILTER (WHERE status = 'leased') AS leased,
            count(*) FILTER (WHERE status = 'failed') AS failed
        FROM tasks
        """
    )

    return {
        "claude": {
            "mode": settings.gateway.mode,
            "model": settings.gateway.model,
            "budget": {
                "window_hours": budget.window_hours,
                "limit_tokens": budget.limit_tokens,
                "used_tokens": budget.used_tokens,
                "remaining_tokens": budget.remaining,
                "fraction_used": round(budget.fraction_used, 4),
                "exhausted": budget.exhausted,
            },
        },
        "counts": dict(counts) if counts else {},
        "master_resume": (
            {
                "id": str(master["id"]),
                "version": master["version"],
                "ats_score": master["ats_score"],
                "ats_grade": master["ats_grade"],
            }
            if master
            else None
        ),
        "queue": dict(queue_state) if queue_state else {},
        "apply_dry_run_only": settings.apply_dry_run_only,
        "storage_backend": settings.storage_backend,
    }


@router.get("/status/claude")
async def claude_health() -> dict[str, Any]:
    """Probe Claude itself. Costs a few tokens, so it is a separate call."""
    try:
        return await get_gateway().healthcheck()
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "mode": get_settings().gateway.mode,
            "detail": f"{type(exc).__name__}: {exc}",
        }
