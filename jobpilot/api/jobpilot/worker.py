"""Queue worker.

Leases tasks from Postgres, runs the pipeline, and keeps the lease alive
while long agent work is in flight. Scales to zero between runs: with no
pending task it does nothing but poll, so a Container Apps scale rule can
take the replica count to zero and a Start click wakes it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from typing import Any, Awaitable, Callable

from . import db, queue
from .config import get_settings
from .gateway import BudgetExceeded, Refused
from .pipelines import apply as apply_pipeline
from .pipelines import discover as discover_pipeline
from .pipelines import resume as resume_pipeline
from .pipelines.base import (
    RunCancelled,
    RunContext,
    RunParked,
    load_context,
    mark_cancelled,
    mark_done,
    PipelineError,
    mark_failed,
    mark_running,
)

log = logging.getLogger(__name__)

PipelineFn = Callable[[RunContext], Awaitable[dict[str, Any]]]
ResumeFn = Callable[[RunContext, dict[str, Any]], Awaitable[dict[str, Any]]]

PIPELINES: dict[str, tuple[PipelineFn, ResumeFn]] = {
    "discover": (discover_pipeline.run, discover_pipeline.resume_after_approval),
    "resume": (resume_pipeline.run, resume_pipeline.resume_after_approval),
    "apply": (apply_pipeline.run, apply_pipeline.resume_after_approval),
}

HEARTBEAT_INTERVAL_S = 60.0
_shutdown = asyncio.Event()



def describe(exc: BaseException) -> str:
    """Turn an exception into something worth showing the user.

    A PipelineError's message was written for a person, so it is shown as
    written. Anything else is a bug, where the class name is often the only
    informative part — "KeyError: 'title'" says more than "'title'".
    """
    if isinstance(exc, PipelineError):
        return str(exc) or "the run failed without saying why"
    return f"{type(exc).__name__}: {exc}"


async def handle_task(task: dict[str, Any]) -> None:
    run_id = str(task["run_id"])
    payload = task.get("payload") or {}
    stage = payload.get("stage") or "start"
    pipeline_name = str(task["kind"]).removeprefix("pipeline:")

    entry = PIPELINES.get(pipeline_name)
    if entry is None:
        await mark_failed(run_id, f"unknown pipeline {pipeline_name!r}")
        return
    start_fn, resume_fn = entry

    ctx = await load_context(run_id)
    await mark_running(run_id)

    try:
        if stage == "resume_after_approval":
            approval = await _load_approval(payload.get("approval_id"))
            if approval is None:
                await mark_failed(run_id, "the approval record has gone missing")
                return
            result = await resume_fn(ctx, approval)
        else:
            result = await start_fn(ctx)
    except RunParked as parked:
        # Not an error: the run is waiting on the user. The approval endpoint
        # will enqueue the follow-up task.
        log.info("run %s parked: %s", run_id, parked.summary)
        return
    except RunCancelled:
        await mark_cancelled(run_id)
        await ctx.log.result("Stopped.")
        return
    except BudgetExceeded as exc:
        await ctx.log.error(str(exc))
        await mark_failed(run_id, str(exc))
        return
    except Refused as exc:
        await ctx.log.error(
            f"Claude declined part of this run ({exc.category}). "
            "The run stopped rather than carrying on with a gap."
        )
        await mark_failed(run_id, str(exc))
        return
    except Exception as exc:  # noqa: BLE001 - the run's failure is its result
        log.exception("run %s failed", run_id)
        await ctx.log.error(describe(exc))
        await mark_failed(run_id, describe(exc))
        return

    await mark_done(run_id, result)


async def _load_approval(approval_id: Any) -> dict[str, Any] | None:
    if not approval_id:
        return None
    row = await db.fetchrow(
        """
        SELECT id, subject_type, subject_id, status, payload, decision_note,
               summary
        FROM approvals WHERE id = $1
        """,
        approval_id,
    )
    if row is None:
        return None
    approval = dict(row)
    approval["id"] = str(approval["id"])
    approval["subject_id"] = (
        str(approval["subject_id"]) if approval["subject_id"] else None
    )
    # selected_ids is written by the decision endpoint into the payload.
    approval["selected_ids"] = (approval.get("payload") or {}).get(
        "selected_ids", []
    )
    return approval


async def _with_heartbeat(task: dict[str, Any]) -> None:
    """Keep the lease fresh so a long run is not reclaimed mid-flight."""
    stop = asyncio.Event()

    async def beat() -> None:
        while not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_INTERVAL_S)
            if stop.is_set():
                return
            try:
                await queue.heartbeat(int(task["id"]))
            except Exception:  # noqa: BLE001 - a failed heartbeat is survivable
                log.warning("heartbeat failed for task %s", task["id"])

    beater = asyncio.create_task(beat())
    try:
        await handle_task(task)
        await queue.complete(int(task["id"]))
    except Exception as exc:  # noqa: BLE001
        log.exception("task %s raised", task["id"])
        retrying = await queue.fail(int(task["id"]), describe(exc))
        if not retrying:
            await mark_failed(str(task["run_id"]), describe(exc))
    finally:
        stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await beater


async def worker_loop() -> None:
    settings = get_settings()
    await db.migrate()
    log.info(
        "worker up: concurrency=%s poll=%ss gateway=%s",
        settings.worker_concurrency,
        settings.worker_poll_interval_s,
        settings.gateway.mode,
    )

    in_flight: set[asyncio.Task[None]] = set()
    reap_counter = 0

    while not _shutdown.is_set():
        in_flight = {task for task in in_flight if not task.done()}
        capacity = settings.worker_concurrency - len(in_flight)

        reap_counter += 1
        if reap_counter % 30 == 0:
            with contextlib.suppress(Exception):
                await queue.reap_expired()

        if capacity <= 0:
            await asyncio.sleep(settings.worker_poll_interval_s)
            continue

        try:
            tasks = await queue.claim(capacity)
        except Exception:  # noqa: BLE001 - keep polling through a blip
            log.exception("failed to claim tasks")
            await asyncio.sleep(2.0)
            continue

        if not tasks:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    _shutdown.wait(), timeout=settings.worker_poll_interval_s
                )
            continue

        for task in tasks:
            log.info("claimed task %s (%s) run=%s", task["id"], task["kind"], task["run_id"])
            in_flight.add(asyncio.create_task(_with_heartbeat(task)))

    if in_flight:
        log.info("draining %s in-flight task(s)", len(in_flight))
        await asyncio.gather(*in_flight, return_exceptions=True)
    await db.close_pool()
    log.info("worker stopped")


def _install_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    for signal_name in ("SIGINT", "SIGTERM"):
        value = getattr(signal, signal_name, None)
        if value is None:
            continue
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(value, _shutdown.set)


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    )
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _install_signal_handlers(loop)
    try:
        loop.run_until_complete(worker_loop())
    except KeyboardInterrupt:
        return 130
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
