"""Run progress events.

Agents write here; the UI reads a tail of the same table over SSE. Keeping
the log in Postgres (rather than an in-process bus) means progress survives
a container restart and any API replica can serve the stream.
"""

from __future__ import annotations

import logging
from typing import Any

from . import db

log = logging.getLogger(__name__)

Level = str  # info | warn | error | result


async def emit(
    run_id: str,
    message: str,
    *,
    agent: str = "",
    level: Level = "info",
    data: dict[str, Any] | None = None,
) -> None:
    await db.execute(
        """
        INSERT INTO run_events (run_id, agent, level, message, data)
        VALUES ($1, $2, $3, $4, $5)
        """,
        run_id,
        agent,
        level,
        message[:4000],
        data or {},
    )


async def tail(run_id: str, after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        SELECT id, agent, level, message, data, created_at
        FROM run_events
        WHERE run_id = $1 AND id > $2
        ORDER BY id
        LIMIT $3
        """,
        run_id,
        after_id,
        limit,
    )
    return [
        {
            "id": r["id"],
            "agent": r["agent"],
            "level": r["level"],
            "message": r["message"],
            "data": r["data"],
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]


class RunLogger:
    """Convenience wrapper handed to every agent.

    Agents never touch the runs table directly; they report through this, so
    progress reporting stays consistent and cheap to change.
    """

    def __init__(self, run_id: str, agent: str = "") -> None:
        self.run_id = run_id
        self.agent = agent

    def bind(self, agent: str) -> "RunLogger":
        return RunLogger(self.run_id, agent)

    async def info(self, message: str, **data: Any) -> None:
        await emit(self.run_id, message, agent=self.agent, level="info", data=data or None)

    async def warn(self, message: str, **data: Any) -> None:
        log.warning("run=%s agent=%s %s", self.run_id, self.agent, message)
        await emit(self.run_id, message, agent=self.agent, level="warn", data=data or None)

    async def error(self, message: str, **data: Any) -> None:
        log.error("run=%s agent=%s %s", self.run_id, self.agent, message)
        await emit(self.run_id, message, agent=self.agent, level="error", data=data or None)

    async def result(self, message: str, **data: Any) -> None:
        await emit(self.run_id, message, agent=self.agent, level="result", data=data or None)

    async def progress(self, fraction: float, phase: str = "") -> None:
        """Update the run's own progress bar."""
        fraction = max(0.0, min(1.0, fraction))
        if phase:
            await db.execute(
                "UPDATE runs SET progress = $2, phase = $3 WHERE id = $1",
                self.run_id,
                fraction,
                phase,
            )
        else:
            await db.execute(
                "UPDATE runs SET progress = $2 WHERE id = $1", self.run_id, fraction
            )
