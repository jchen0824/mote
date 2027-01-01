import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import job_trace
import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import schema
from personal_agent.models import Job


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

    # What each test's jobs did, for formal/approval-flow/check_traces.py.
    traced = request.node.get_closest_marker("untraced") is None
    test = f"{request.path.stem}.{request.node.name}".replace("/", "_")
    log = request.config.rootpath / "test-results" / "step-logs" / f"{test}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.unlink(missing_ok=True)
    job_trace.note_approvals(monkeypatch)

    async def database_ddl(statement):
        engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                await connection.exec_driver_sql(statement)
        finally:
            await engine.dispose()

    async def initialize():
        engine = create_async_engine(test_url)
        try:
            await schema.migrate(engine)
            if traced:
                await job_trace.install(engine)
        finally:
            await engine.dispose()

    async def save_trace():
        engine = create_async_engine(test_url)
        try:
            log.write_text(await job_trace.recorded(engine))
        finally:
            await engine.dispose()

    asyncio.run(database_ddl(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    try:
        asyncio.run(initialize())
        yield test_url.render_as_string(hide_password=False)
        if traced:
            asyncio.run(save_trace())
    finally:
        asyncio.run(database_ddl(f'DROP DATABASE "{name}"'))


@pytest.fixture
def a_job():
    """Build a job the way a runner gets it from the worker."""

    def build(job_id, prompt):
        return Job(
            id=job_id,
            request_key=job_id,
            prompt=prompt,
            due_at=datetime.now(UTC),
            status="queued",
            attempts=0,
        )

    return build
