from collections.abc import Awaitable, Callable
from typing import Literal, cast
from uuid import uuid4

from sqlalchemy import Connection, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .models import Job, Paused
from .store import approvals, arguments_hash, jobs, paused_runs

# One persistent personal workspace. A session-level lock serializes all writers.
WORKSPACE_LOCK = 734921012


async def run_once(
    engine: AsyncEngine, runner: Callable[[Job], Awaitable[str | Paused]]
) -> Literal["completed", "waiting_approval"] | None:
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
        await connection.commit()
        try:
            result = await runner(job)
        except Exception as error:
            await connection.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(status="failed", error=type(error).__name__)
            )
            await connection.commit()
            raise
        if isinstance(result, Paused):
            await _pause(connection, job["id"], result)
            await connection.commit()
            return "waiting_approval"
        await connection.execute(delete(paused_runs).where(paused_runs.c.job_id == job["id"]))
        await connection.execute(
            update(jobs).where(jobs.c.id == job["id"]).values(status="completed", result=result)
        )
        await connection.commit()
        return "completed"


async def _pause(connection: AsyncConnection, job_id: str, paused: Paused) -> None:
    await connection.execute(
        update(jobs).where(jobs.c.id == job_id).values(status="waiting_approval", result=None)
    )
    saved = insert(paused_runs).values(job_id=job_id, state=paused.state)
    await connection.execute(
        saved.on_conflict_do_update(
            index_elements=[paused_runs.c.job_id],
            set_={"state": saved.excluded.state, "saved_at": func.now()},
        )
    )
    requests = insert(approvals).values(
        [
            {
                "id": str(uuid4()),
                "job_id": job_id,
                "call_id": call.call_id,
                "tool": call.tool,
                "arguments": call.arguments,
                "arguments_hash": arguments_hash(call.arguments),
                "decision": "pending",
            }
            for call in paused.calls
        ]
    )
    await connection.execute(
        requests.on_conflict_do_update(
            index_elements=[approvals.c.job_id, approvals.c.call_id],
            set_={
                "tool": requests.excluded.tool,
                "arguments": requests.excluded.arguments,
                "arguments_hash": requests.excluded.arguments_hash,
                "decision": "pending",
                "decided_at": None,
            },
        )
    )
