import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from personal_agent.cli import timestamp
from personal_agent.store import enqueue, list_jobs, record_answer, retry
from personal_agent.worker import WORKSPACE_LOCK, run_once


def test_schedule_requires_explicit_timezone():
    with pytest.raises(argparse.ArgumentTypeError):
        timestamp("2026-12-01T09:00:00")
    assert timestamp("2026-12-01T09:00:00+08:00").utcoffset() == timedelta(hours=8)


@pytest.mark.integration
def test_deduplication_and_future_schedule(database):
    async def scenario():
        engine = create_async_engine(database)
        due = datetime.now(UTC) + timedelta(days=1)
        try:
            first = await enqueue(engine, "Prepare brief", due, "brief")
            assert await enqueue(engine, "Prepare brief", due, "brief") == first
            with pytest.raises(ValueError, match="different task"):
                await enqueue(engine, "Different brief", due, "brief")

            async def unexpected(job):
                pytest.fail("A future task must not execute")

            assert await run_once(engine, unexpected) is None
            assert len(await list_jobs(engine)) == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_concurrent_workers_and_completed_job(database):
    async def scenario():
        engine = create_async_engine(database)
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def runner(job):
            calls.append(job["id"])
            entered.set()
            await release.wait()
            return "Verified draft"

        try:
            await enqueue(engine, "Prepare brief", datetime.now(UTC), "brief")
            first = asyncio.create_task(run_once(engine, runner))
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert await run_once(engine, runner) is None
            release.set()
            assert await first == "completed"
            assert await run_once(engine, runner) is None
            assert len(calls) == 1
            row = (await list_jobs(engine))[0]
            assert row["result"] == "Verified draft"
            assert row["status"] == "completed"
        finally:
            release.set()
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_an_early_answer_is_visible_while_the_next_job_waits_for_memory(database):
    async def scenario():
        engine = create_async_engine(database)
        answered = asyncio.Event()
        memory_done = asyncio.Event()
        order = []

        async def slow_memory(job):
            await record_answer(engine, job, "Verified draft")
            answered.set()
            await memory_done.wait()
            order.append("memory saved")
            return "Verified draft"

        async def following(job):
            order.append(job["prompt"])
            return "Second answer"

        try:
            first_id = await enqueue(engine, "First", datetime.now(UTC), "first")
            await enqueue(engine, "Second", datetime.now(UTC), "second")
            first = asyncio.create_task(run_once(engine, slow_memory))
            await asyncio.wait_for(answered.wait(), timeout=5)
            rows = {row["id"]: row for row in await list_jobs(engine)}
            assert rows[first_id]["status"] == "completed"
            assert rows[first_id]["result"] == "Verified draft"
            # The second job is due, but the workspace is still in use.
            assert await run_once(engine, following) is None
            memory_done.set()
            assert await first == "completed"
            assert await run_once(engine, following) == "completed"
            assert order == ["memory saved", "Second"]
        finally:
            memory_done.set()
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_a_failure_after_the_answer_keeps_the_job_completed(database):
    async def scenario():
        engine = create_async_engine(database)

        async def snapshot_fails(job):
            await record_answer(engine, job, "Verified draft")
            raise OSError("disk full")

        async def unexpected(job):
            pytest.fail("An answered job must not run again")

        try:
            job_id = await enqueue(engine, "Prepare brief", datetime.now(UTC), "brief")
            with pytest.raises(OSError):
                await run_once(engine, snapshot_fails)
            row = (await list_jobs(engine))[0]
            assert (row["status"], row["result"], row["error"]) == (
                "completed",
                "Verified draft",
                "OSError",
            )
            assert await run_once(engine, unexpected) is None
            with pytest.raises(ValueError):
                await retry(engine, job_id)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_an_attempt_that_lost_the_job_cannot_save_its_answer(database):
    async def scenario():
        engine = create_async_engine(database)
        stale = []

        async def interrupted(job):
            stale.append(job)
            raise asyncio.CancelledError

        async def successor(job):
            with pytest.raises(RuntimeError, match="no longer owns"):
                await record_answer(engine, stale[0], "Stale answer")
            await record_answer(engine, job, "Current answer")
            return "Current answer"

        try:
            await enqueue(engine, "Prepare brief", datetime.now(UTC), "brief")
            with pytest.raises(asyncio.CancelledError):
                await run_once(engine, interrupted)
            assert await run_once(engine, successor) == "completed"
            assert (await list_jobs(engine))[0]["result"] == "Current answer"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_failed_job_requires_retry(database):
    async def scenario():
        engine = create_async_engine(database)

        async def fail(job):
            raise RuntimeError("Sensitive payload must not be persisted as error text")

        async def succeed(job):
            return "Recovered"

        try:
            job_id = await enqueue(engine, "Prepare brief", datetime.now(UTC), "brief")
            with pytest.raises(RuntimeError):
                await run_once(engine, fail)
            row = (await list_jobs(engine))[0]
            assert row["error"] == "RuntimeError"
            assert await run_once(engine, succeed) is None
            await retry(engine, job_id)
            assert await run_once(engine, succeed) == "completed"
            assert (await list_jobs(engine))[0]["attempts"] == 2
            with pytest.raises(ValueError):
                await retry(engine, job_id)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("cancel_at", ["lock_commit", "runner"])
def test_cancelled_worker_releases_lock_to_another_session(database, monkeypatch, cancel_at):
    async def scenario():
        engine = create_async_engine(database)
        successor = create_async_engine(database)
        paused = asyncio.Event()
        wait_forever = asyncio.Event()
        commit = AsyncConnection.commit

        async def pause_commit(connection):
            # The advisory lock query already succeeded when the worker gets here.
            if connection.engine is engine and not paused.is_set():
                paused.set()
                await wait_forever.wait()
            await commit(connection)

        async def runner(job):
            paused.set()
            await wait_forever.wait()

        async def recover(job):
            return "Completed by successor"

        try:
            await enqueue(engine, "Prepare brief", datetime.now(UTC), "brief")
            if cancel_at == "lock_commit":
                monkeypatch.setattr(AsyncConnection, "commit", pause_commit)
            worker = asyncio.create_task(run_once(engine, runner))
            try:
                await asyncio.wait_for(paused.wait(), timeout=5)
                async with successor.connect() as observer:
                    lock_sql = text("SELECT pg_try_advisory_lock(:key)")
                    assert await observer.scalar(lock_sql, {"key": WORKSPACE_LOCK}) is False
                    worker.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(worker, timeout=5)
                    assert await observer.scalar(lock_sql, {"key": WORKSPACE_LOCK}) is True
                    assert (
                        await observer.scalar(
                            text("SELECT pg_advisory_unlock(:key)"), {"key": WORKSPACE_LOCK}
                        )
                        is True
                    )
            finally:
                if not worker.done():
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            assert (await list_jobs(successor))[0]["status"] == (
                "queued" if cancel_at == "lock_commit" else "running"
            )
            assert await run_once(successor, recover)
            row = (await list_jobs(successor))[0]
            assert row["status"] == "completed"
            assert row["result"] == "Completed by successor"
            assert row["attempts"] == (1 if cancel_at == "lock_commit" else 2)
        finally:
            await successor.dispose()
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_process_crash_releases_lock_and_recovers_job(database):
    async def seed():
        engine = create_async_engine(database)
        await enqueue(engine, "Prepare brief", datetime.now(UTC), "brief")
        await engine.dispose()

    asyncio.run(seed())
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio, os
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from personal_agent.worker import run_once
async def crash(job):
    os._exit(23)
asyncio.run(run_once(create_async_engine(os.environ['TEST_DATABASE_URL']), crash))
""",
        ],
        env={**os.environ, "TEST_DATABASE_URL": database},
        timeout=20,
        check=False,
    )
    assert result.returncode == 23

    async def recover():
        engine = create_async_engine(database)

        async def runner(job):
            return "Recovered after process exit"

        try:
            assert (await list_jobs(engine))[0]["status"] == "running"
            assert await run_once(engine, runner) == "completed"
            row = (await list_jobs(engine))[0]
            assert row["status"] == "completed"
            assert row["attempts"] == 2
        finally:
            await engine.dispose()

    asyncio.run(recover())


@pytest.mark.integration
def test_sdk_conversation_survives_new_engine(database):
    from agents.extensions.memory import SQLAlchemySession

    async def scenario():
        engine = create_async_engine(database)
        session = SQLAlchemySession("storage-test", engine=engine, create_tables=True)
        await session.clear_session()
        await session.add_items([{"role": "user", "content": "I prefer concise updates."}])
        await engine.dispose()
        replacement = create_async_engine(database)
        try:
            restored = SQLAlchemySession("storage-test", engine=replacement)
            items = await restored.get_items()
            assert items[0]["content"] == "I prefer concise updates."
            await restored.clear_session()
        finally:
            await replacement.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("dies_at", ["start", "complete"])
def test_worker_dying_as_it_commits_leaves_the_job_to_the_next_one(database, monkeypatch, dies_at):
    """The step is already in the step log then, so its transaction decides whether it counts."""

    def last_logged_step():
        log = Path(os.environ["MOTE_STEP_LOG"])
        return json.loads(log.read_text().splitlines()[-1])["step"] if log.exists() else None

    async def scenario():
        engine = create_async_engine(database)
        successor = create_async_engine(database)
        commit = AsyncConnection.commit

        async def commit_or_die(connection):
            if connection.engine is engine and last_logged_step() == dies_at:
                pid = await connection.scalar(text("SELECT pg_backend_pid()"))
                async with successor.connect() as other:
                    # Wait up to 5 seconds for the session to end, so the commit cannot win.
                    kill = text("SELECT pg_terminate_backend(:pid, 5000)")
                    assert await other.scalar(kill, {"pid": pid})
            await commit(connection)

        async def runner(job):
            return "done"

        try:
            await enqueue(engine, "Prepare brief", datetime.now(UTC), "brief")
            with monkeypatch.context() as patch:
                patch.setattr(AsyncConnection, "commit", commit_or_die)
                with pytest.raises(DBAPIError):
                    await run_once(engine, runner)
            [job] = await list_jobs(successor)
            assert job["status"] == ("queued" if dies_at == "start" else "running")
            assert await run_once(successor, runner) == "completed"
            [job] = await list_jobs(successor)
            assert job["attempts"] == (1 if dies_at == "start" else 2)
        finally:
            await successor.dispose()
            await engine.dispose()

    asyncio.run(scenario())
