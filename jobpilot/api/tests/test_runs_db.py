"""Run lifecycle against a real database.

Skipped unless JOBPILOT_TEST_DATABASE_URL points at a disposable Postgres.
The rest of the suite is deliberately DB-free and runs in a second; this file
covers the parts whose whole behaviour *is* the SQL — the queue's exactly-once
claim, and the reaper that stops a dead worker from bricking a section.
"""

from __future__ import annotations

import os
import uuid

import pytest

DSN = os.environ.get("JOBPILOT_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(not DSN, reason="set JOBPILOT_TEST_DATABASE_URL to run"),
    pytest.mark.asyncio,
]

if DSN:
    os.environ["DATABASE_URL"] = DSN


@pytest.fixture
async def database():
    from jobpilot import db

    await db.migrate()
    yield db
    await db.close_pool()


@pytest.fixture
async def user(database):
    user_id = str(uuid.uuid4())
    await database.ensure_user(user_id, f"{user_id}@test.invalid")
    yield user_id
    await database.execute("DELETE FROM users WHERE id = $1", user_id)


class TestQueue:
    async def test_create_run_enqueues_exactly_one_task(self, database, user):
        from jobpilot.pipelines.base import create_run

        run_id = await create_run(user, "discover", {})
        count = await database.fetchval(
            "SELECT count(*) FROM tasks WHERE run_id = $1", run_id
        )
        assert count == 1

    async def test_a_task_is_claimed_exactly_once(self, database, user):
        """Two workers racing must not both get the same row."""
        from jobpilot import queue
        from jobpilot.pipelines.base import create_run

        run_id = await create_run(user, "discover", {})

        first = await queue.claim(limit=5)
        second = await queue.claim(limit=5)
        assert len([t for t in first if str(t["run_id"]) == run_id]) == 1
        assert not [t for t in second if str(t["run_id"]) == run_id]

    async def test_an_expired_lease_is_reclaimed(self, database, user):
        """A worker that dies mid-task must not strand the work."""
        from jobpilot import queue
        from jobpilot.pipelines.base import create_run

        run_id = await create_run(user, "discover", {})
        await queue.claim(limit=5)
        await database.execute(
            """
            UPDATE tasks SET lease_until = now() - interval '1 minute'
            WHERE run_id = $1
            """,
            run_id,
        )
        await queue.reap_expired()
        again = await queue.claim(limit=5)
        assert len([t for t in again if str(t["run_id"]) == run_id]) == 1


class TestReaper:
    async def test_a_cancelling_run_with_no_worker_is_finished(self, database, user):
        """Regression: Stop with no worker left the section stuck for ever.

        `cancelling` only becomes `cancelled` when a worker notices. If the
        worker is gone, active_run kept reporting the run and the Start button
        never came back.
        """
        from jobpilot.pipelines.base import active_run, create_run

        run_id = await create_run(user, "discover", {})
        await database.execute(
            """
            UPDATE runs SET status = 'cancelling',
                            started_at = now() - interval '10 minutes'
            WHERE id = $1
            """,
            run_id,
        )
        # No task row, so nothing owns this run.
        await database.execute("DELETE FROM tasks WHERE run_id = $1", run_id)

        assert await active_run(user, "discover") is None
        status = await database.fetchval("SELECT status FROM runs WHERE id = $1", run_id)
        assert status == "cancelled"

    async def test_a_running_run_with_no_worker_fails_with_an_explanation(
        self, database, user
    ):
        from jobpilot.pipelines.base import active_run, create_run

        run_id = await create_run(user, "discover", {})
        await database.execute(
            """
            UPDATE runs SET status = 'running',
                            started_at = now() - interval '10 minutes'
            WHERE id = $1
            """,
            run_id,
        )
        await database.execute("DELETE FROM tasks WHERE run_id = $1", run_id)

        assert await active_run(user, "discover") is None
        row = await database.fetchrow(
            "SELECT status, error FROM runs WHERE id = $1", run_id
        )
        assert row["status"] == "failed"
        assert "safe to start it again" in row["error"]

    async def test_a_run_with_a_live_lease_is_left_alone(self, database, user):
        """A long stage holds a heartbeated lease; it is working, not dead."""
        from jobpilot import queue
        from jobpilot.pipelines.base import active_run, create_run

        run_id = await create_run(user, "discover", {})
        await database.execute(
            """
            UPDATE runs SET status = 'running',
                            started_at = now() - interval '30 minutes'
            WHERE id = $1
            """,
            run_id,
        )
        await database.execute(
            """
            UPDATE tasks SET status = 'leased', lease_until = now() + interval '5 minutes'
            WHERE run_id = $1
            """,
            run_id,
        )
        current = await active_run(user, "discover")
        assert current is not None and current["status"] == "running"

    async def test_a_pending_task_protects_a_queued_run(self, database, user):
        """Scaled to zero with work waiting is normal, not abandoned."""
        from jobpilot.pipelines.base import active_run, create_run

        run_id = await create_run(user, "discover", {})
        await database.execute(
            "UPDATE runs SET created_at = now() - interval '10 minutes' WHERE id = $1",
            run_id,
        )
        current = await active_run(user, "discover")
        assert current is not None
        assert current["status"] == "queued"

    async def test_a_fresh_run_is_inside_the_grace_period(self, database, user):
        from jobpilot.pipelines.base import active_run, create_run

        run_id = await create_run(user, "discover", {})
        await database.execute("DELETE FROM tasks WHERE run_id = $1", run_id)
        # Just created, so not yet eligible even with no task.
        current = await active_run(user, "discover")
        assert current is not None

    async def test_a_finished_run_is_untouched(self, database, user):
        from jobpilot.pipelines.base import create_run, reap_abandoned_runs

        run_id = await create_run(user, "discover", {})
        await database.execute(
            """
            UPDATE runs SET status = 'done', finished_at = now(),
                            started_at = now() - interval '1 hour'
            WHERE id = $1
            """,
            run_id,
        )
        await database.execute("DELETE FROM tasks WHERE run_id = $1", run_id)
        await reap_abandoned_runs(user, "discover")
        status = await database.fetchval("SELECT status FROM runs WHERE id = $1", run_id)
        assert status == "done"

    async def test_an_awaiting_approval_run_is_never_reaped(self, database, user):
        """Parked runs have no worker by design — that is the whole point."""
        from jobpilot.pipelines.base import active_run, create_run

        run_id = await create_run(user, "resume", {})
        await database.execute(
            """
            UPDATE runs SET status = 'awaiting_approval',
                            started_at = now() - interval '2 days'
            WHERE id = $1
            """,
            run_id,
        )
        await database.execute("DELETE FROM tasks WHERE run_id = $1", run_id)
        current = await active_run(user, "resume")
        assert current is not None
        assert current["status"] == "awaiting_approval"
