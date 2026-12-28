"""Connectors: named MCP servers the operator adds, turns on and off, and removes.

A connector is a `[[provider]]` entry kept in the database instead of in the MOTE_TOOLS
file, so it can change without a worker restart. It holds settings and the names of host
variables, never their values, and it grants nothing: its tools go through the same
grants, approvals and audit as any other. Enabling one also saves how its server
defines each allowed tool, because a grant names a tool and not what the server says it
does; the runner withholds a tool whose definition no longer matches. Only the operator's
CLI writes this table.
"""

import json
from collections.abc import Mapping
from dataclasses import replace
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
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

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
    # Tool name on the server -> its definition as JSON text, saved by `enable`. NULL
    # until then. Text, so PostgreSQL cannot normalize a number and make it look changed.
    Column("definitions", JSONB),
)


def _resolved(
    name: str, config: Mapping[str, Any], definitions: Mapping[str, str] | None = None
) -> ToolRegistry:
    registry = connector_registry(config, f"connector {name!r}")
    # With nothing saved, every tool is withheld until the operator enables the connector.
    pinned = definitions or {}
    servers = tuple(replace(server, pinned=pinned) for server in registry.servers)
    return replace(registry, servers=servers)


async def load(engine: AsyncEngine, enabled: bool | None = True) -> ToolRegistry:
    """Resolve the enabled connectors, or all of them when `enabled` is None."""
    query = select(connectors.c.name, connectors.c.config, connectors.c.definitions).order_by(
        connectors.c.name
    )
    if enabled is not None:
        query = query.where(connectors.c.enabled == enabled)
    async with engine.connect() as connection:
        rows = (await connection.execute(query)).all()
    return merge_registries(_resolved(*row) for row in rows)


async def registry_of(engine: AsyncEngine, name: str) -> ToolRegistry:
    """Resolve one connector, enabled or not."""
    async with engine.connect() as connection:
        row = (
            await connection.execute(
                select(connectors.c.config, connectors.c.definitions).where(
                    connectors.c.name == name
                )
            )
        ).one_or_none()
    if row is None:
        raise ValueError(f"Unknown connector {name!r}")
    return _resolved(name, *row)


async def listing(engine: AsyncEngine) -> list[dict[str, object]]:
    async with engine.connect() as connection:
        rows = await connection.execute(select(connectors).order_by(connectors.c.name))
        return [
            {
                **row,
                "definitions": {
                    tool: json.loads(definition)
                    for tool, definition in (row["definitions"] or {}).items()
                },
            }
            for row in rows.mappings()
        ]


async def _clear_permissions(connection: AsyncConnection, name: str, tools: list[str]) -> int:
    """Make sure nothing the operator allowed under these tool names outlives this change.

    Grants and approvals are matched by tool name, not by the server behind it. Holding
    the workspace lock proves no job is running with other settings, and a paused job
    that waits on one of these tools blocks the change, because its approval would let
    the call through to a different server. The grants are revoked; returns how many.
    """
    if not await connection.scalar(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": WORKSPACE_LOCK}
    ):
        raise ValueError(f"A job is running. Add or remove {name!r} when it is done")
    waiting = await connection.scalar(
        select(approvals.c.job_id)
        .join(paused_runs, paused_runs.c.pause_id == approvals.c.pause_id)
        .where(approvals.c.tool.in_(tools))
        .limit(1)
    )
    if waiting is not None:
        raise ValueError(
            f"Job {waiting} is paused on a call to a tool of {name!r}. Decide the call and "
            "let the job finish first"
        )
    revoked = await connection.execute(delete(grants).where(grants.c.tool.in_(tools)))
    return revoked.rowcount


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
    tools = [spec.name for spec in added.specs]
    async with engine.begin() as connection:
        saved = await connection.execute(
            insert(connectors)
            .values(name=name, config=config, enabled=False)
            .on_conflict_do_nothing(index_elements=[connectors.c.name])
        )
        if saved.rowcount != 1:
            raise ValueError(f"Connector {name!r} already exists")
        # A provider that left the MOTE_TOOLS file leaves its grants and approvals behind.
        revoked = await _clear_permissions(connection, name, tools)
    return {
        "connector": name,
        "enabled": False,
        "tools": tools,
        "grants_revoked": revoked,
    }


async def _set(engine: AsyncEngine, name: str, **values: object) -> None:
    async with engine.begin() as connection:
        changed = await connection.execute(
            update(connectors).where(connectors.c.name == name).values(**values)
        )
        if changed.rowcount != 1:
            raise ValueError(f"Unknown connector {name!r}")


async def enable(engine: AsyncEngine, name: str, definitions: Mapping[str, str]) -> None:
    """Offer a connector's tools, as defined here, to the jobs that start after this."""
    await _set(engine, name, enabled=True, definitions=dict(definitions))


async def disable(engine: AsyncEngine, name: str) -> None:
    """Stop offering a connector's tools to new jobs. Its accepted definitions stay."""
    await _set(engine, name, enabled=False)


async def remove(engine: AsyncEngine, name: str) -> int:
    """Delete a connector and the grants for its tools; return how many it revoked.

    A later connector may reuse the name for another server, so this is refused while a
    job may still use the old one. `disable` always works, and stops new jobs.
    """
    tools = [spec.name for spec in (await registry_of(engine, name)).specs]
    async with engine.begin() as connection:
        revoked = await _clear_permissions(connection, name, tools)
        deleted = await connection.execute(delete(connectors).where(connectors.c.name == name))
        if deleted.rowcount != 1:
            raise ValueError(f"Unknown connector {name!r}")
        return revoked
