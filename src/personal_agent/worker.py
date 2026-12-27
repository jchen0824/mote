from collections.abc import Awaitable, Callable
from typing import Literal, cast
from uuid import uuid4

from sqlalchemy import Connection, case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .models import Job, Paused
from .store import (
    approvals,
    arguments_hash,
    jobs,
    log_step,
    paused_runs,
    storable_object,
    storable_text,
)

# One persistent personal workspace. A session-level lock serializes all writers.
WORKSPACE_LOCK = 734921012


async def run_once(
    engine: AsyncEngine, runner: Callable[[Job], Awaitable[str | Paused]]
) -> Literal["completed", "waiting_approval"] | None:
    # The runner may save the answer early with store.record_answer. The lock is still held
    # until the runner returns, so the next job starts only after memory is on disk.
    async with engine.connect() as connection:
        # Closing the physical session releases its lock even on cancellation.
        await connection.run_sync(Connection.detach)
        locked = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKSPACE_LOCK}
        )
        await connection.commit()
        if not locked:
            return None
        # Owning the workspace lock proves any earlier running job lost its worker.
        row = (
            (
                await connection.execute(
                    select(jobs)
                    .where(
                        jobs.c.status.in_(["queued", "running"]),
                        jobs.c.due_at <= func.now(),
                    )
                    .order_by(jobs.c.due_at, jobs.c.id)
                    .limit(1)
                    .with_for_update()
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            await connection.commit()
            return None
        job = cast(Job, dict(row))
        await connection.execute(
            update(jobs)
            .where(jobs.c.id == job["id"])
            .values(status="running", attempts=jobs.c.attempts + 1, error=None)
        )
        attempt = job["attempts"] + 1
        await log_step(connection, job["id"], "start", attempt=attempt)
        await connection.commit()
        try:
            result = await runner(job)
        except Exception as error:
            # A job whose answer is already saved stays completed: only its memory or
            # snapshot failed, and running it again would repeat its effects.
            await connection.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    status=case((jobs.c.status == "completed", "completed"), else_="failed"),
                    error=type(error).__name__,
                )
            )
            await log_step(connection, job["id"], "fail", attempt=attempt)
            await connection.commit()
            raise
        if isinstance(result, Paused):
            await _pause(connection, job["id"], result)
            await log_step(connection, job["id"], "pause", attempt=attempt)
            await connection.commit()
            return "waiting_approval"
        await connection.execute(delete(paused_runs).where(paused_runs.c.job_id == job["id"]))
        await connection.execute(
            update(jobs)
            .where(jobs.c.id == job["id"])
            .values(status="completed", result=storable_text(result))
        )
        await log_step(connection, job["id"], "complete", attempt=attempt)
        await connection.commit()
        return "completed"


async def _pause(connection: AsyncConnection, job_id: str, paused: Paused) -> None:
    """Save the run and one new approval per paused call, each under a UUID Mote makes.

    Every pause gets new rows, even when the provider repeats a call id it used in an
    earlier pause of this job: that earlier approval keeps its decision, and the new
    call waits for its own. Nothing here updates an existing approval.
    """
    pause_id = str(uuid4())
    # The same replacement as in control.invoke_tool, so the operator sees and approves
    # the arguments that will run, and their hashes match.
    requested = [(call, storable_object(call.arguments)) for call in paused.calls]
    await connection.execute(
        update(jobs).where(jobs.c.id == job_id).values(status="waiting_approval", result=None)
    )
    saved = insert(paused_runs).values(job_id=job_id, pause_id=pause_id, state=paused.state)
    await connection.execute(
        saved.on_conflict_do_update(
            index_elements=[paused_runs.c.job_id],
            set_={
                "pause_id": saved.excluded.pause_id,
                "state": saved.excluded.state,
                "saved_at": func.now(),
            },
        )
    )
    await connection.execute(
        insert(approvals).values(
            [
                {
                    "id": str(uuid4()),
                    "job_id": job_id,
                    "pause_id": pause_id,
                    "call_id": call.call_id,
                    "tool": call.tool,
                    "arguments": arguments,
                    "arguments_hash": arguments_hash(arguments),
                    "decision": "pending",
                }
                for call, arguments in requested
            ]
        )
    )
