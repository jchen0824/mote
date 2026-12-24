import asyncio
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import schema


def pytest_addoption(parser):
    parser.addoption("--update-architecture", action="store_true", help="Rewrite Mermaid diagrams")
    parser.addoption("--fail-on-skip", action="store_true", help="Reject skipped tests in CI gates")


def pytest_sessionfinish(session, exitstatus):
    if session.config.getoption("--fail-on-skip"):
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter and reporter.stats.get("skipped"):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def maintenance_url(value):
    message = "TEST_DATABASE_URL must be a postgresql+asyncpg URL for /postgres"
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise pytest.UsageError(message) from None
    if (
        url.drivername != "postgresql+asyncpg"
        or url.database != "postgres"
        or {"dbname", "database", "dsn"} & url.query.keys()
    ):
        raise pytest.UsageError(message)
    return url


@pytest.fixture
def database(request, monkeypatch):
    value = os.getenv("TEST_DATABASE_URL")
    if not value:
        pytest.skip("Set TEST_DATABASE_URL to a PostgreSQL maintenance URL with CREATEDB access")

    admin_url = maintenance_url(value)
    name = f"mote_test_{uuid4().hex}"
    test_url = admin_url.set(database=name)

    # Each test's job state changes, for formal/approval-flow/check_traces.py. Set in the
    # environment so a worker the test starts as a separate process logs them too.
    test = f"{request.path.stem}.{request.node.name}".replace("/", "_")
    log = request.config.rootpath / "test-results" / "step-logs" / f"{test}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.unlink(missing_ok=True)
    monkeypatch.setenv("MOTE_STEP_LOG", str(log))

    async def database_ddl(statement):
        engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                await connection.exec_driver_sql(statement)
        finally:
            await engine.dispose()

    async def keep_committed_steps():
        """Drop the steps whose transaction never committed, such as a worker that died there."""
        engine = create_async_engine(admin_url)
        status = text("SELECT pg_xact_status(CAST(CAST(:id AS text) AS xid8))")
        try:
            async with engine.connect() as connection:
                kept = [
                    line
                    for line in log.read_text().splitlines(keepends=True)
                    if await connection.scalar(status, {"id": json.loads(line)["transaction"]})
                    == "committed"
                ]
        finally:
            await engine.dispose()
        log.write_text("".join(kept))

    async def initialize():
        engine = create_async_engine(test_url)
        try:
            await schema.migrate(engine)
        finally:
            await engine.dispose()

    asyncio.run(database_ddl(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    try:
        asyncio.run(initialize())
        yield test_url.render_as_string(hide_password=False)
    finally:
        if log.exists():
            asyncio.run(keep_committed_steps())
        asyncio.run(database_ddl(f'DROP DATABASE "{name}"'))
