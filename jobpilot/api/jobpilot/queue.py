"""Postgres-backed work queue.

Using `FOR UPDATE SKIP LOCKED` instead of Service Bus means local dev and
Azure behave identically and there is one less managed dependency to pay
for and secure. Leases make a worker crash recoverable: an expired lease is
simply reclaimed.
"""

from __future__ import annotations

import logging
from typing import Any

from . import db
from .config import get_settings

log = logging.getLogger(__name__)


async def enqueue(
    run_id: str,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    max_attempts: int = 3,
) -> int:
    return int(
        await db.fetchval(
            """
            INSERT INTO tasks (run_id, kind, payload, max_attempts)
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
            run_id,
            kind,
            payload or {},
            max_attempts,
        )
    )


async def claim(limit: int = 1) -> list[dict[str, Any]]:
    """Atomically lease up to `limit` pending tasks."""
    lease_s = get_settings().run_lease_seconds
    rows = await db.fetch(
        """
        WITH picked AS (
            SELECT id FROM tasks
            WHERE status = 'pending' AND available_at <= now()
            ORDER BY id
            FOR UPDATE SKIP LOCKED
            LIMIT $1
        )
        UPDATE tasks t
        SET status = 'leased',
            attempts = t.attempts + 1,
            lease_until = now() + make_interval(secs => $2)
        FROM picked
        WHERE t.id = picked.id
        RETURNING t.id, t.run_id, t.kind, t.payload, t.attempts, t.max_attempts
        """,
        limit,
        lease_s,
    )
    return db.rows_to_dicts(rows)


async def complete(task_id: int) -> None:
    await db.execute(
        "UPDATE tasks SET status = 'done', lease_until = NULL WHERE id = $1", task_id
    )


async def fail(task_id: int, error: str, *, retry_in_s: int = 30) -> bool:
    """Mark a task failed. Returns True if it will be retried."""
    row = await db.fetchrow(
        """
        UPDATE tasks
        SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'pending' END,
            last_error = $2,
            lease_until = NULL,
            available_at = now() + make_interval(secs => $3)
        WHERE id = $1
        RETURNING status
        """,
        task_id,
        error[:4000],
        retry_in_s,
    )
    return bool(row and row["status"] == "pending")


async def reap_expired() -> int:
    """Return tasks whose worker died back to the pending pool."""
    result = await db.execute(
        """
        UPDATE tasks
        SET status = 'pending', lease_until = NULL
        WHERE status = 'leased' AND lease_until IS NOT NULL AND lease_until < now()
        """
    )
    # asyncpg returns e.g. "UPDATE 3"
    try:
        count = int(result.split()[-1])
    except (ValueError, IndexError):
        count = 0
    if count:
        log.warning("reclaimed %s expired task lease(s)", count)
    return count


async def heartbeat(task_id: int) -> None:
    """Extend a lease during long agent work."""
    lease_s = get_settings().run_lease_seconds
    await db.execute(
        "UPDATE tasks SET lease_until = now() + make_interval(secs => $2) WHERE id = $1",
        task_id,
        lease_s,
    )
