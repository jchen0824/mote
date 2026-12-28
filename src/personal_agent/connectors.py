"""Connectors: named MCP servers the operator adds, turns on and off, and removes.

A connector is a `[[provider]]` entry kept in the database instead of in the MOTE_TOOLS
file, so it can change without a worker restart. It holds settings and the names of host
variables, never their values, and it grants nothing: its tools go through the same
grants, approvals and audit as any other. Only the operator's CLI writes this table.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    delete,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncEngine

from .control import grants
from .store import approvals, paused_runs, storable_object
from .tools import ToolRegistry, connector_registry, merge_registries
from .worker import WORKSPACE_LOCK

metadata = MetaData()
connectors = Table(
    "agent_connectors",
    metadata,
    # The provider id, which prefixes the connector's tool names.
    Column("name", String, primary_key=True),
    Column("config", JSONB, nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)


def _resolved(name: str, config: Mapping[str, Any]) -> ToolRegistry:
    return connector_registry(config, f"connector {name!r}")


async def load(engine: AsyncEngine, enabled: bool | None = True) -> ToolRegistry:
    """Resolve the enabled connectors, or all of them when `enabled` is None."""
    query = select(connectors.c.name, connectors.c.config).order_by(connectors.c.name)
    if enabled is not None:
        query = query.where(connectors.c.enabled == enabled)
    async with engine.connect() as connection:
        rows = (await connection.execute(query)).all()
    return merge_registries(_resolved(name, config) for name, config in rows)


async def registry_of(engine: AsyncEngine, name: str) -> ToolRegistry:
    """Resolve one connector, enabled or not."""
    async with engine.connect() as connection:
        config = await connection.scalar(
            select(connectors.c.config).where(connectors.c.name == name)
        )
    if config is None:
        raise ValueError(f"Unknown connector {name!r}")
    return _resolved(name, config)


async def listing(engine: AsyncEngine) -> list[dict[str, object]]:
    async with engine.connect() as connection:
        rows = await connection.execute(select(connectors).order_by(connectors.c.name))
        return [dict(row) for row in rows.mappings()]


async def add(
    engine: AsyncEngine, config: Mapping[str, Any], configured: ToolRegistry
) -> dict[str, object]:
    """Save a new connector, turned off. Its names must be free, here and in `configured`.

    There is no way to edit one: a changed command or allow list is a different thing to
    grant, so the operator removes the connector, which revokes its grants, and adds it.
    """
    config = storable_object(config)
    name = str(config["id"])
    added = _resolved(name, config)
    merge_registries([configured, await load(engine, enabled=None), added])
    async with engine.begin() as connection:
        saved = await connection.execute(
            insert(connectors)
            .values(name=name, config=config, enabled=False)
            .on_conflict_do_nothing(index_elements=[connectors.c.name])
        )
        if saved.rowcount != 1:
            raise ValueError(f"Connector {name!r} already exists")
        # A provider that left the MOTE_TOOLS file leaves its grants behind. They were
        # given to that server, so a connector with the same tool names starts with none.
        tools = [spec.name for spec in added.specs]
        revoked = await connection.execute(delete(grants).where(grants.c.tool.in_(tools)))
    return {
        "connector": name,
        "enabled": False,
        "tools": tools,
        "grants_revoked": revoked.rowcount,
    }


async def set_enabled(engine: AsyncEngine, name: str, enabled: bool) -> None:
    """Turn a connector on or off for the jobs that start after this."""
    async with engine.begin() as connection:
        changed = await connection.execute(
            update(connectors).where(connectors.c.name == name).values(enabled=enabled)
        )
        if changed.rowcount != 1:
            raise ValueError(f"Unknown connector {name!r}")


async def remove(engine: AsyncEngine, name: str) -> int:
    """Delete a connector and the grants for its tools; return how many it revoked.

    A later connector may reuse the name for another server, so nothing the operator
    allowed for this one may carry over. Holding the workspace lock proves no job is
    running with the old settings, and a paused job that waits on one of these tools
    blocks the removal, because its approval would let the call through to the new server.
    """
    tools = [spec.name for spec in (await registry_of(engine, name)).specs]
    async with engine.begin() as connection:
        if not await connection.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": WORKSPACE_LOCK}
        ):
            raise ValueError(
                f"A job is running. Disable {name!r} now, and remove it when the job is done"
            )
        waiting = await connection.scalar(
            select(approvals.c.job_id)
            .join(paused_runs, paused_runs.c.pause_id == approvals.c.pause_id)
            .where(approvals.c.tool.in_(tools))
            .limit(1)
        )
        if waiting is not None:
            raise ValueError(
                f"Job {waiting} is paused on a call to {name!r}. Decide the call and let the "
                "job finish first; `connector disable` stops new jobs from using it"
            )
        deleted = await connection.execute(delete(connectors).where(connectors.c.name == name))
        if deleted.rowcount != 1:
            raise ValueError(f"Unknown connector {name!r}")
        revoked = await connection.execute(delete(grants).where(grants.c.tool.in_(tools)))
        return revoked.rowcount
