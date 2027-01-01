"""The database schema: Alembic revisions, applied by `personal-agent init`.

The revisions ship inside the package, so an installed CLI upgrades a database
without the repository checked out. There is no `create_all`: every schema change
is a new revision under `migrations/versions`.
"""

from collections.abc import Sequence
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.environment import NameFilterParentNames, NameFilterType
from sqlalchemy import Connection, MetaData, inspect
from sqlalchemy.ext.asyncio import AsyncEngine

from . import connectors, control, plugins, store

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
#: The schema `create_all` produced before per-tool grants existed.
BASELINE = "0001"
TARGET_METADATA: Sequence[MetaData] = (
    store.metadata,
    control.metadata,
    connectors.metadata,
    plugins.metadata,
)
#: Tables this project owns. The SDK writes its own session tables to the same
#: database, so autogenerate must never propose dropping them.
TABLES = frozenset(table for metadata in TARGET_METADATA for table in metadata.tables)


def include_name(
    name: str | None, type_: NameFilterType, parent_names: NameFilterParentNames
) -> bool:
    """Restrict autogenerate to the tables above."""
    return name in TABLES if type_ == "table" else True


def config(connection: Connection | None = None) -> Config:
    """Point Alembic at the packaged revisions, optionally reusing a live connection."""
    result = Config()
    result.set_main_option("script_location", str(MIGRATIONS))
    if connection is not None:
        result.attributes["connection"] = connection
    return result


def _upgrade(connection: Connection) -> None:
    inspector = inspect(connection)
    present = set(inspector.get_table_names())
    if present & TABLES and "alembic_version" not in present:
        is_baseline = "agent_goals" in present and any(
            column["name"] == "allow_notify" for column in inspector.get_columns("agent_goals")
        )
        if not is_baseline:
            raise ValueError(
                "This database holds Mote tables but no alembic_version row, and its "
                "agent_goals table does not match revision 0001, which still has "
                "allow_notify. Back the database up and reconcile it by hand."
            )
        command.stamp(config(connection), BASELINE)
    command.upgrade(config(connection), "head")


async def migrate(engine: AsyncEngine) -> None:
    """Bring the database to the newest revision, stamping a pre-Alembic one first.

    One transaction, so a database that was never stamped is either stamped and
    upgraded or left exactly as it was. A second run changes nothing.
    """
    async with engine.begin() as connection:
        await connection.run_sync(_upgrade)
