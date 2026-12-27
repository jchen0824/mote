import json
import math
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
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
    delete,
    func,
    select,
    update,
)
from sqlalchemy import cast as cast_sql
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .models import Job, OperatorDecision, Resume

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
    # Mote makes a new id each time the run pauses; that pause's approvals carry it.
    Column("pause_id", String, nullable=False),
    Column("state", Text, nullable=False),
    Column("saved_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)
approvals = Table(
    "agent_approvals",
    metadata,
    # Mote's own UUID: the operator approves or denies it, and _approved checks it.
    Column("id", String, primary_key=True),
    Column("job_id", String, ForeignKey(jobs.c.id), nullable=False),
    Column("pause_id", String, nullable=False),
    # The model provider's id for the paused call, kept only to resume the saved run.
    # Providers may reuse it, so it identifies a call within one pause and no further.
    Column("call_id", String, nullable=False),
    Column("tool", String, nullable=False),
    Column("arguments", JSONB, nullable=False),
    Column("arguments_hash", String, nullable=False),
    Column("decision", String, nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("decided_at", DateTime(timezone=True)),
    UniqueConstraint("pause_id", "call_id"),
)


# PostgreSQL stores neither NUL nor half of a surrogate pair, in text or in JSONB.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def storable_text(value: str) -> str:
    """Replace the characters PostgreSQL refuses with U+FFFD."""
    return UNSTORABLE.sub("\ufffd", value)


def storable_json(value: object) -> object:
    """Copy a JSON value from a model or a tool so that JSONB accepts all of it.

    Saving happens after a call has run, so a refused value would lose the record of
    the call. NaN and the infinities are not JSON; they become null.
    """
    if isinstance(value, str):
        return storable_text(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Mapping):
        return {storable_text(str(name)): storable_json(item) for name, item in value.items()}
    if isinstance(value, list | tuple):
        return [storable_json(item) for item in value]
    return value


def storable_object(value: Mapping[str, object]) -> dict[str, object]:
    return cast(dict[str, object], storable_json(value))


def arguments_hash(arguments: Mapping[str, object]) -> str:
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def _append(path: Path, line: str) -> None:
    with path.open("a") as log:
        log.write(line)


async def log_step(connection: AsyncConnection, job_id: str, step: str, **details: object) -> None:
    """Append one state change of a job to the file `MOTE_STEP_LOG` names, if it is set.

    Call it last before the commit, while the change still holds its row lock, so one
    job's steps land in the order they happened. The state is read back from the
    database, not from what the caller meant to write. A line can outlive its change if
    the commit then fails, so each names its transaction for `pg_xact_status` to settle.
    The integration tests set the variable and drop the lines that never committed;
    formal/approval-flow/check_traces.py then checks every step against the TLA+ model.
    Arguments appear only as their hash.
    """
    path = os.environ.get("MOTE_STEP_LOG")
    if not path:
        return
    status = await connection.scalar(select(jobs.c.status).where(jobs.c.id == job_id))
    if status is None:
        return
    saved = await connection.scalar(
        select(paused_runs.c.pause_id).where(paused_runs.c.job_id == job_id)
    )
    rows = await connection.execute(
        select(
            approvals.c.id,
            approvals.c.pause_id,
            approvals.c.call_id,
            approvals.c.tool,
            approvals.c.arguments_hash,
            approvals.c.decision,
        ).where(approvals.c.job_id == job_id)
    )
    transaction = await connection.scalar(select(cast_sql(func.pg_current_xact_id(), Text)))
    line = {
        "transaction": transaction,
        "job_id": job_id,
        "step": step,
        **details,
        "status": status,
        "saved_pause_id": saved,
        "approvals": [dict(row) for row in rows.mappings()],
    }
    _append(Path(path), json.dumps(line) + "\n")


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


async def record_answer(engine: AsyncEngine, job: Job, answer: str) -> None:
    """Complete a job as soon as its answer exists, while its worker updates memory.

    `job` is the row as the worker read it, before it counted this attempt. If another
    worker has started the job since, this attempt no longer owns it and saves nothing.
    """
    async with engine.begin() as connection:
        saved = await connection.execute(
            update(jobs)
            .where(
                jobs.c.id == job["id"],
                jobs.c.status == "running",
                jobs.c.attempts == job["attempts"] + 1,
            )
            .values(status="completed", result=storable_text(answer))
        )
        if saved.rowcount != 1:
            raise RuntimeError("This attempt no longer owns the job")
        await connection.execute(delete(paused_runs).where(paused_runs.c.job_id == job["id"]))
        await log_step(connection, job["id"], "answer", attempt=job["attempts"] + 1)


async def retry(engine: AsyncEngine, job_id: str) -> None:
    async with engine.begin() as connection:
        result = await connection.execute(
            update(jobs)
            .where(jobs.c.id == job_id, jobs.c.status == "failed")
            .values(status="queued", error=None, due_at=datetime.now(UTC))
        )
        if result.rowcount != 1:
            raise ValueError("Retry requires an existing failed job")
        await log_step(connection, job_id, "retry")


async def paused_run(engine: AsyncEngine, job_id: str) -> Resume | None:
    async with engine.connect() as connection:
        saved = (
            (await connection.execute(select(paused_runs).where(paused_runs.c.job_id == job_id)))
            .mappings()
            .one_or_none()
        )
        if saved is None:
            return None
        # Only this pause's approvals: an earlier pause may have used the same call id.
        decided = await connection.execute(
            select(approvals.c.id, approvals.c.call_id, approvals.c.decision).where(
                approvals.c.job_id == job_id,
                approvals.c.pause_id == saved["pause_id"],
                approvals.c.decision != "pending",
            )
        )
        return Resume(
            state=saved["state"],
            decided_by_call_id={
                call_id: OperatorDecision(approval_id=id_, approved=decision == "approved")
                for id_, call_id, decision in decided
            },
        )
