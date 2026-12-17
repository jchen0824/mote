import json
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from typing import cast
from uuid import uuid4

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncEngine

from .models import Job, Resume

metadata = MetaData()
jobs = Table(
    "agent_jobs",
    metadata,
    Column("id", String, primary_key=True),
    Column("request_key", String, nullable=False, unique=True),
    Column("prompt", Text, nullable=False),
    Column("due_at", DateTime(timezone=True), nullable=False),
    Column("status", String, nullable=False),
    Column("attempts", Integer, nullable=False, default=0),
    Column("result", Text),
    Column("error", Text),
)
paused_runs = Table(
    "agent_paused_runs",
    metadata,
    Column("job_id", String, ForeignKey(jobs.c.id), primary_key=True),
    Column("state", Text, nullable=False),
    Column("saved_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)
approvals = Table(
    "agent_approvals",
    metadata,
    Column("id", String, primary_key=True),
    Column("job_id", String, ForeignKey(jobs.c.id), nullable=False),
    Column("call_id", String, nullable=False),
    Column("tool", String, nullable=False),
    Column("arguments", JSONB, nullable=False),
    Column("arguments_hash", String, nullable=False),
    Column("decision", String, nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("decided_at", DateTime(timezone=True)),
    UniqueConstraint("job_id", "call_id"),
)


def arguments_hash(arguments: Mapping[str, object]) -> str:
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


async def enqueue(engine: AsyncEngine, prompt: str, due_at: datetime, key: str) -> str:
    if not prompt.strip():
        raise ValueError("Task prompt must contain text")
    if due_at.tzinfo is None:
        raise ValueError("The scheduled time must include a timezone")
    async with engine.begin() as connection:
        await connection.execute(
            insert(jobs)
            .values(
                id=str(uuid4()),
                request_key=key,
                prompt=prompt,
                due_at=due_at,
                status="queued",
                attempts=0,
            )
            .on_conflict_do_nothing(index_elements=[jobs.c.request_key])
        )
        row = (
            (await connection.execute(select(jobs).where(jobs.c.request_key == key)))
            .mappings()
            .one()
        )
        if row["prompt"] != prompt or row["due_at"] != due_at:
            raise ValueError("Request key already belongs to a different task or time")
        return row["id"]


async def list_jobs(engine: AsyncEngine) -> list[Job]:
    async with engine.connect() as connection:
        rows = await connection.execute(select(jobs).order_by(jobs.c.due_at))
        return [cast(Job, dict(row)) for row in rows.mappings()]


async def retry(engine: AsyncEngine, job_id: str) -> None:
    async with engine.begin() as connection:
        result = await connection.execute(
            update(jobs)
            .where(jobs.c.id == job_id, jobs.c.status == "failed")
            .values(status="queued", error=None, due_at=datetime.now(UTC))
        )
        if result.rowcount != 1:
            raise ValueError("Retry requires an existing failed job")


async def paused_run(engine: AsyncEngine, job_id: str) -> Resume | None:
    async with engine.connect() as connection:
        state = await connection.scalar(
            select(paused_runs.c.state).where(paused_runs.c.job_id == job_id)
        )
        if state is None:
            return None
        decided = await connection.execute(
            select(approvals.c.call_id, approvals.c.decision).where(
                approvals.c.job_id == job_id, approvals.c.decision != "pending"
            )
        )
        return Resume(
            state=state,
            approved_by_call_id={call_id: decision == "approved" for call_id, decision in decided},
        )
