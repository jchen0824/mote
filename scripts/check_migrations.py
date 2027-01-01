"""Fail when the SQLAlchemy tables and the Alembic revisions disagree.

Creates a scratch database from TEST_DATABASE_URL, runs `alembic upgrade head`, then
`alembic check`, which exits non-zero when autogenerate would emit any operation. A
table or column changed in code without a new revision therefore fails CI.
"""

import asyncio
import os
import subprocess
import sys
from uuid import uuid4

import asyncpg

ADVICE = (
    "The models in store.py/control.py/connectors.py/plugins.py and the revisions in "
    "src/personal_agent/migrations/versions disagree. Add a revision:\n"
    "  uv run alembic revision --autogenerate --rev-id NNNN -m 'describe the change'\n"
    "then review it, and never edit a revision that has shipped."
)


def plain(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def admin(url: str, sql: str) -> None:
    connection = await asyncpg.connect(plain(url))
    try:
        await connection.execute(sql)
    finally:
        await connection.close()


def main() -> int:
    maintenance = os.environ.get("TEST_DATABASE_URL", "")
    if not maintenance.startswith("postgresql+asyncpg://") or not maintenance.endswith("/postgres"):
        print("Set TEST_DATABASE_URL to a postgresql+asyncpg:// /postgres maintenance URL")
        return 1
    name = f"mote_migrations_{uuid4().hex}"
    asyncio.run(admin(maintenance, f'CREATE DATABASE "{name}"'))
    try:
        env = {**os.environ, "DATABASE_URL": maintenance.rsplit("/", 1)[0] + f"/{name}"}
        for step in (["upgrade", "head"], ["check"]):
            result = subprocess.run(["alembic", *step], env=env, text=True, capture_output=True)
            print(result.stdout + result.stderr, end="")
            if result.returncode:
                print(f"alembic {' '.join(step)} failed.\n{ADVICE}")
                return 1
    finally:
        asyncio.run(admin(maintenance, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    print("Schema migrations match the models")
    return 0


if __name__ == "__main__":
    sys.exit(main())
