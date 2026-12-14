"""Alembic environment for the packaged revisions.

`personal_agent.schema.migrate` passes its own connection in `config.attributes`, so
the application and its tests migrate on the engine they already hold. The `alembic`
CLI has no connection to pass and opens one from `DATABASE_URL` instead.
"""

import asyncio

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import schema
from personal_agent.config import Settings


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=list(schema.TARGET_METADATA),
        include_name=schema.include_name,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(Settings.from_env().database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


live = context.config.attributes.get("connection")
if isinstance(live, Connection):
    do_run_migrations(live)
else:
    asyncio.run(run_async_migrations())
