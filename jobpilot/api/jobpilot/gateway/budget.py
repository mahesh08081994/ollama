"""Concurrency and token-budget guard.

A Claude subscription has usage limits that roll every few hours. Without a
guard, one Start click that scores 300 jobs would spend the whole window.
This module is why the matcher prefilters in cheap Python before any Claude
call: the budget is treated as a scarce resource with an explicit ledger.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from .. import db
from ..config import get_settings

log = logging.getLogger(__name__)

_semaphore: asyncio.Semaphore | None = None
_sem_limit = 0
_cache: tuple[float, int] | None = None  # (fetched_at, tokens_used)
_CACHE_TTL_S = 20.0


def semaphore() -> asyncio.Semaphore:
    global _semaphore, _sem_limit
    limit = get_settings().gateway.max_concurrency
    if _semaphore is None or _sem_limit != limit:
        _semaphore = asyncio.Semaphore(limit)
        _sem_limit = limit
    return _semaphore


@dataclass
class BudgetStatus:
    window_hours: int
    limit_tokens: int
    used_tokens: int

    @property
    def remaining(self) -> int:
        return max(0, self.limit_tokens - self.used_tokens)

    @property
    def fraction_used(self) -> float:
        if self.limit_tokens <= 0:
            return 0.0
        return min(1.0, self.used_tokens / self.limit_tokens)

    @property
    def exhausted(self) -> bool:
        return self.limit_tokens > 0 and self.used_tokens >= self.limit_tokens


async def status(*, use_cache: bool = True) -> BudgetStatus:
    global _cache
    gateway = get_settings().gateway
    now = time.monotonic()
    if use_cache and _cache and now - _cache[0] < _CACHE_TTL_S:
        used = _cache[1]
    else:
        used = int(
            await db.fetchval(
                """
                SELECT COALESCE(SUM(tokens_in + tokens_out), 0)
                FROM claude_usage
                WHERE created_at > now() - make_interval(hours => $1)
                """,
                gateway.budget_window_hours,
            )
            or 0
        )
        _cache = (now, used)
    return BudgetStatus(
        window_hours=gateway.budget_window_hours,
        limit_tokens=gateway.budget_tokens_per_window,
        used_tokens=used,
    )


def invalidate_cache() -> None:
    global _cache
    _cache = None


async def record(
    *,
    agent: str,
    mode: str,
    model: str,
    tokens_in: int,
    tokens_out: int,
    cache_read: int = 0,
    cache_write: int = 0,
    duration_ms: int = 0,
    ok: bool = True,
    detail: str = "",
    user_id: str | None = None,
    run_id: str | None = None,
) -> None:
    """Append to the token ledger and keep the run's own counters current."""
    await db.execute(
        """
        INSERT INTO claude_usage
            (user_id, run_id, agent, mode, model, tokens_in, tokens_out,
             cache_read, cache_write, duration_ms, ok, detail)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
        """,
        user_id,
        run_id,
        agent,
        mode,
        model,
        tokens_in,
        tokens_out,
        cache_read,
        cache_write,
        duration_ms,
        ok,
        detail[:2000],
    )
    if run_id:
        await db.execute(
            """
            UPDATE runs
            SET tokens_in = tokens_in + $2, tokens_out = tokens_out + $3
            WHERE id = $1
            """,
            run_id,
            tokens_in,
            tokens_out,
        )
    invalidate_cache()
