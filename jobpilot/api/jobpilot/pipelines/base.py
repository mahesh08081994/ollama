"""Run lifecycle shared by the three pipelines.

A run is a row, not an in-process object. Progress, phase and checkpointed
state all live in Postgres, so a run survives a container restart, any
replica can report on it, and a run parked at an approval gate costs nothing
while it waits.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .. import db, events, queue
from ..events import RunLogger
from ..gateway import Gateway, get_gateway
from ..models import Preferences, ResumeContent

log = logging.getLogger(__name__)


class PipelineError(Exception):
    """A run failed for a reason the user should read.

    Distinct from a bug. The worker shows a bug as "KeyError: 'title'",
    because the class name is the only part that means anything there. This
    carries a message already written for a person, so it is shown bare —
    "RuntimeError:" in front of an explanation only makes it look broken.
    """


class RunCancelled(Exception):
    """The user pressed Stop."""


class RunParked(Exception):
    """The run is waiting on a human decision; not an error."""

    def __init__(self, approval_id: str, summary: str) -> None:
        super().__init__(summary)
        self.approval_id = approval_id
        self.summary = summary


@dataclass
class RunContext:
    run_id: str
    user_id: str
    pipeline: str
    params: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    log: RunLogger = field(init=False)
    gateway: Gateway = field(init=False)

    def __post_init__(self) -> None:
        self.log = RunLogger(self.run_id)
        self.gateway = get_gateway()

    # --- lifecycle --------------------------------------------------------

    async def ensure_not_cancelled(self) -> None:
        cancelled = await db.fetchval(
            "SELECT cancel_requested FROM runs WHERE id = $1", self.run_id
        )
        if cancelled:
            raise RunCancelled()

    async def checkpoint(self, **updates: Any) -> None:
        """Persist agent state so a resumed run does not redo finished work."""
        self.state.update(updates)
        await db.execute(
            "UPDATE runs SET state = $2 WHERE id = $1", self.run_id, self.state
        )

    async def phase(self, name: str, progress: float | None = None) -> None:
        if progress is None:
            await db.execute(
                "UPDATE runs SET phase = $2 WHERE id = $1", self.run_id, name
            )
        else:
            await db.execute(
                "UPDATE runs SET phase = $2, progress = $3 WHERE id = $1",
                self.run_id,
                name,
                max(0.0, min(1.0, progress)),
            )
        await self.log.info(name)

    async def park_for_approval(
        self,
        *,
        subject_type: str,
        summary: str,
        payload: dict[str, Any],
        subject_id: str | None = None,
    ) -> None:
        """Create the approval gate and stop the run until it is decided."""
        approval_id = str(
            await db.fetchval(
                """
                INSERT INTO approvals
                    (user_id, run_id, subject_type, subject_id, summary, payload)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id
                """,
                self.user_id,
                self.run_id,
                subject_type,
                subject_id,
                summary[:1000],
                payload,
            )
        )
        await db.execute(
            """
            UPDATE runs
            SET status = 'awaiting_approval', phase = $2
            WHERE id = $1
            """,
            self.run_id,
            summary[:200],
        )
        await self.log.result(summary, approval_id=approval_id, gate=subject_type)
        raise RunParked(approval_id, summary)

    # --- data access ------------------------------------------------------

    async def preferences(self) -> Preferences:
        row = await db.fetchrow(
            "SELECT preferences FROM profiles WHERE user_id = $1", self.user_id
        )
        raw = (row["preferences"] if row else {}) or {}
        # Per-run overrides from the Start call beat the stored profile.
        raw = {**raw, **(self.params.get("preferences") or {})}
        return Preferences.model_validate(raw)

    async def career_graph(self) -> dict[str, Any]:
        row = await db.fetchrow(
            "SELECT career_graph FROM profiles WHERE user_id = $1", self.user_id
        )
        return (row["career_graph"] if row else {}) or {}

    async def save_career_graph(self, graph: dict[str, Any]) -> None:
        await db.execute(
            """
            UPDATE profiles SET career_graph = $2, updated_at = now()
            WHERE user_id = $1
            """,
            self.user_id,
            graph,
        )

    async def master_resume(self) -> tuple[str | None, ResumeContent | None]:
        row = await db.fetchrow(
            """
            SELECT id, content FROM resumes
            WHERE user_id = $1 AND is_master
            LIMIT 1
            """,
            self.user_id,
        )
        if row is None:
            return None, None
        return str(row["id"]), ResumeContent.model_validate(row["content"])

    async def answer_bank(self) -> list[dict[str, Any]]:
        rows = await db.fetch(
            """
            SELECT question_key, question_text, answer, kind
            FROM answer_bank WHERE user_id = $1 ORDER BY question_key
            """,
            self.user_id,
        )
        return db.rows_to_dicts(rows)


async def create_run(
    user_id: str, pipeline: str, params: dict[str, Any] | None = None
) -> str:
    """Create a run and queue it. This is what a Start click does."""
    run_id = str(
        await db.fetchval(
            """
            INSERT INTO runs (user_id, pipeline, params, status)
            VALUES ($1, $2, $3, 'queued')
            RETURNING id
            """,
            user_id,
            pipeline,
            params or {},
        )
    )
    await queue.enqueue(run_id, f"pipeline:{pipeline}", {"stage": "start"})
    return run_id


async def load_context(run_id: str) -> RunContext:
    row = await db.fetchrow(
        "SELECT id, user_id, pipeline, params, state FROM runs WHERE id = $1",
        run_id,
    )
    if row is None:
        raise LookupError(f"run {run_id} not found")
    return RunContext(
        run_id=str(row["id"]),
        user_id=str(row["user_id"]),
        pipeline=row["pipeline"],
        params=row["params"] or {},
        state=row["state"] or {},
    )


async def mark_running(run_id: str) -> None:
    await db.execute(
        """
        UPDATE runs
        SET status = 'running',
            started_at = COALESCE(started_at, now()),
            error = NULL
        WHERE id = $1
        """,
        run_id,
    )


async def mark_done(run_id: str, result: dict[str, Any] | None = None) -> None:
    await db.execute(
        """
        UPDATE runs
        SET status = 'done', progress = 1, finished_at = now(), result = $2
        WHERE id = $1
        """,
        run_id,
        result or {},
    )


async def mark_failed(run_id: str, error: str) -> None:
    await db.execute(
        """
        UPDATE runs
        SET status = 'failed', finished_at = now(), error = $2
        WHERE id = $1
        """,
        run_id,
        error[:4000],
    )


async def mark_cancelled(run_id: str) -> None:
    await db.execute(
        """
        UPDATE runs
        SET status = 'cancelled', finished_at = now(), phase = 'stopped by you'
        WHERE id = $1
        """,
        run_id,
    )


async def request_cancel(run_id: str) -> None:
    await db.execute(
        """
        UPDATE runs
        SET cancel_requested = TRUE,
            status = CASE WHEN status IN ('queued','awaiting_approval')
                          THEN 'cancelled' ELSE 'cancelling' END,
            finished_at = CASE WHEN status IN ('queued','awaiting_approval')
                               THEN now() ELSE finished_at END
        WHERE id = $1
        """,
        run_id,
    )


# How long a run may sit in a working state with no queue entry before we
# call it abandoned. Only wide enough to cover the gap between inserting the
# run and enqueueing its first task.
ABANDONED_GRACE_SECONDS = 120


async def reap_abandoned_runs(user_id: str, pipeline: str) -> int:
    """Finish runs whose worker went away.

    A run only moves out of `running` or `cancelling` because a worker moves
    it. If the worker dies — crashed, evicted, scaled to zero mid-task — the
    run keeps those states for ever, `active_run` keeps reporting it, and the
    section's Start button never comes back. Pressing Stop with no worker
    running would brick that section permanently.

    The queue is the authority on whether anyone owns a run: a live worker
    holds a lease and heartbeats it. So a working run with no pending task
    and no unexpired lease has nobody behind it, and saying so is more honest
    than showing a progress bar that will never move.
    """
    rows = await db.fetch(
        """
        UPDATE runs r
        SET status = CASE WHEN r.status = 'cancelling' THEN 'cancelled'
                          ELSE 'failed' END,
            error = CASE
                WHEN r.status = 'cancelling' THEN r.error
                ELSE 'The worker stopped before this run finished. Nothing was '
                     'left half-applied — every change waits for your approval '
                     'first — so it is safe to start it again.'
            END,
            finished_at = now()
        WHERE r.user_id = $1
          AND r.pipeline = $2
          AND r.status IN ('queued', 'running', 'cancelling')
          AND COALESCE(r.started_at, r.created_at)
              < now() - make_interval(secs => $3)
          AND NOT EXISTS (
              SELECT 1 FROM tasks t
              WHERE t.run_id = r.id
                AND (
                    t.status = 'pending'
                    OR (t.status = 'leased' AND t.lease_until > now())
                )
          )
        RETURNING r.id, r.status
        """,
        user_id,
        pipeline,
        float(ABANDONED_GRACE_SECONDS),
    )
    for row in rows:
        log.warning("reaped abandoned run %s -> %s", row["id"], row["status"])
        await events.emit(
            str(row["id"]),
            "The worker went away, so this run was closed. Starting it again is safe.",
            level="warn",
        )
    return len(rows)


async def active_run(user_id: str, pipeline: str) -> dict[str, Any] | None:
    """One run per section at a time: a second Start returns the first.

    Abandoned runs are swept first, so a dead worker cannot leave the section
    stuck behind a Stop button that nothing will ever answer.
    """
    await reap_abandoned_runs(user_id, pipeline)
    row = await db.fetchrow(
        """
        SELECT id, status, phase, progress FROM runs
        WHERE user_id = $1 AND pipeline = $2
          AND status IN ('queued', 'running', 'awaiting_approval', 'cancelling')
        ORDER BY created_at DESC LIMIT 1
        """,
        user_id,
        pipeline,
    )
    return dict(row) if row else None


def json_safe(value: Any) -> Any:
    """Make agent output storable: drop anything JSON cannot carry."""
    return json.loads(json.dumps(value, default=str))
