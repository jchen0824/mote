"""The Alembic revisions must agree with the models and upgrade a pre-Alembic database.

`personal_agent.schema.migrate` is the only path that builds or changes the schema.
These tests drive it against a fresh database and against the shape SQLAlchemy's
`create_all` produced at commit 1f63d30, before per-tool grants existed.
"""

import asyncio
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control, plugins, schema, store
from personal_agent.models import OperatorDecision
from personal_agent.tools import BUILTIN_SPECS

DAY = datetime(2030, 1, 1, 2, tzinfo=UTC)  # 10:00 Singapore, before the meeting.
# The default table names of the SDK's SQLAlchemySession, which no revision creates.
SDK_TABLES = """
CREATE TABLE agent_sessions (session_id VARCHAR NOT NULL, PRIMARY KEY (session_id));
CREATE TABLE agent_messages (id SERIAL NOT NULL, PRIMARY KEY (id));
"""
BRIEF = "Status\nMaterials pending."
OLD_SCHEMA = """
DROP TABLE IF EXISTS alembic_version, agent_action_attempts, agent_effects, agent_events,
    agent_event_jobs, agent_grants, agent_goals, agent_approvals, agent_paused_runs,
    agent_connectors, agent_connector_credentials, agent_plugins, agent_skills,
    agent_skill_files CASCADE;

CREATE TABLE agent_goals (
    id VARCHAR NOT NULL,
    resource_id VARCHAR NOT NULL,
    instructions TEXT NOT NULL,
    headings JSONB NOT NULL,
    allow_notify BOOLEAN NOT NULL,
    active BOOLEAN NOT NULL,
    revision INTEGER NOT NULL,
    starts_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (id)
);

CREATE TABLE agent_event_jobs (
    job_id VARCHAR NOT NULL,
    goal_id VARCHAR NOT NULL,
    revision INTEGER NOT NULL,
    PRIMARY KEY (job_id),
    FOREIGN KEY(job_id) REFERENCES agent_jobs (id),
    FOREIGN KEY(goal_id) REFERENCES agent_goals (id)
);

CREATE TABLE agent_events (
    id VARCHAR NOT NULL,
    goal_id VARCHAR NOT NULL,
    event_key VARCHAR NOT NULL,
    payload JSONB NOT NULL,
    decision VARCHAR NOT NULL,
    job_id VARCHAR,
    received_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (goal_id, event_key),
    FOREIGN KEY(goal_id) REFERENCES agent_goals (id),
    FOREIGN KEY(job_id) REFERENCES agent_jobs (id)
);

CREATE TABLE agent_effects (
    id VARCHAR NOT NULL,
    goal_id VARCHAR NOT NULL,
    revision INTEGER NOT NULL,
    kind VARCHAR NOT NULL,
    job_id VARCHAR NOT NULL,
    text TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (goal_id, revision, kind),
    FOREIGN KEY(goal_id) REFERENCES agent_goals (id),
    FOREIGN KEY(job_id) REFERENCES agent_jobs (id)
);

CREATE TABLE agent_action_attempts (
    id VARCHAR NOT NULL,
    job_id VARCHAR NOT NULL,
    kind VARCHAR NOT NULL,
    text TEXT NOT NULL,
    outcome VARCHAR NOT NULL,
    effect_id VARCHAR,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(effect_id) REFERENCES agent_effects (id)
);

DELETE FROM agent_jobs;
INSERT INTO agent_jobs (id, request_key, prompt, due_at, status, attempts)
VALUES ('old-job', 'event-old-job', 'Keep the brief current',
        TIMESTAMP WITH TIME ZONE '2030-01-01 00:00:00+00', 'running', 1),
       ('quiet-job', 'event-quiet-job', 'Keep the other brief current',
        TIMESTAMP WITH TIME ZONE '2030-01-01 00:00:00+00', 'running', 1);

INSERT INTO agent_goals
    (id, resource_id, instructions, headings, allow_notify, active, revision, starts_at)
VALUES ('allowed', 'meeting-1', 'Keep the brief current', '["Status"]'::jsonb,
        true, true, 1, TIMESTAMP WITH TIME ZONE '2030-01-02 04:00:00+00'),
       ('quiet', 'meeting-2', 'Keep the other brief current', '["Status"]'::jsonb,
        false, true, 1, TIMESTAMP WITH TIME ZONE '2030-01-02 04:00:00+00');

INSERT INTO agent_event_jobs (job_id, goal_id, revision)
VALUES ('old-job', 'allowed', 1), ('quiet-job', 'quiet', 1);

INSERT INTO agent_effects (id, goal_id, revision, kind, job_id, text)
VALUES ('old-effect', 'allowed', 1, 'save_brief', 'old-job', 'Status\nMaterials pending.'),
       ('quiet-effect', 'quiet', 1, 'save_brief', 'quiet-job', 'Status\nMaterials pending.');

INSERT INTO agent_action_attempts (id, job_id, kind, text, outcome, effect_id)
VALUES ('old-attempt', 'old-job', 'save_brief', 'Status\nMaterials pending.',
        'accepted', 'old-effect');
"""


def head() -> str:
    revision = ScriptDirectory.from_config(schema.config()).get_current_head()
    assert revision is not None
    return revision


def models() -> MetaData:
    """store and control metadata in one object, which compare_metadata requires."""
    combined = MetaData()
    for metadata in schema.TARGET_METADATA:
        for table in metadata.tables.values():
            table.to_metadata(combined)
    return combined


def drift(connection):
    context = MigrationContext.configure(
        connection, opts={"include_name": schema.include_name, "compare_type": True}
    )
    return compare_metadata(context, models())


def revision_of(connection):
    return MigrationContext.configure(connection).get_current_revision()


async def run_script(engine, script):
    """Run a multi-statement script through asyncpg, as psql would."""
    async with engine.connect() as connection:
        raw = await connection.get_raw_connection()
        await raw.driver_connection.execute(script)


async def inspect_database(database, work):
    engine = create_async_engine(database)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(work)
    finally:
        await engine.dispose()


@pytest.mark.integration
def test_upgraded_schema_matches_the_models(database):
    """A database the migrations built leaves autogenerate nothing to propose."""
    assert asyncio.run(inspect_database(database, drift)) == []
    assert asyncio.run(inspect_database(database, revision_of)) == head()


@pytest.mark.integration
def test_autogenerate_ignores_tables_this_project_does_not_own(database):
    """The SDK creates its session tables in the same database; never drop them."""

    async def scenario():
        engine = create_async_engine(database, isolation_level="AUTOCOMMIT")
        try:
            await run_script(engine, SDK_TABLES)
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    assert asyncio.run(inspect_database(database, drift)) == []


@pytest.mark.integration
def test_migrating_an_upgraded_database_changes_nothing(database):
    async def scenario():
        engine = create_async_engine(database)
        try:
            await schema.migrate(engine)
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    assert asyncio.run(inspect_database(database, drift)) == []
    assert asyncio.run(inspect_database(database, revision_of)) == head()


@pytest.mark.integration
@pytest.mark.untraced
def test_pre_alembic_database_is_stamped_and_keeps_its_notify_grant(database):
    """An untracked database created before grants existed upgrades in place."""

    async def scenario():
        engine = create_async_engine(database)
        script = create_async_engine(database, isolation_level="AUTOCOMMIT")
        try:
            await run_script(script, OLD_SCHEMA)
            await schema.migrate(engine)

            async def call(job_id, tool, text):
                result = await control.invoke_tool(
                    engine, job_id, BUILTIN_SPECS[tool], {"text": text}, now=DAY
                )
                return result["outcome"]

            # The goal created with allow_notify = true can still notify.
            assert await call("old-job", "notify", "Brief ready") == "accepted"
            # The goal created without it cannot, even though its brief exists.
            assert await call("quiet-job", "notify", "Brief ready") == "denied_permission"
            # The backfilled key still suppresses a retry of the brief saved before the move.
            assert await call("old-job", "save_brief", "Status\nRewritten after the migration") == (
                "duplicate"
            )
            state = await control.inspect_state(engine)
            assert [(g["tool"], g["goal_id"]) for g in state["agent_grants"]] == [
                ("notify", "allowed")
            ]
            migrated = next(e for e in state["agent_effects"] if e["id"] == "old-effect")
            assert migrated["tool"] == "save_brief"
            assert migrated["arguments"] == {"text": BRIEF}
            assert migrated["idempotency_key"] == "allowed:1:save_brief"
            assert migrated["result"] is None
            attempt = next(a for a in state["agent_action_attempts"] if a["id"] == "old-attempt")
            assert attempt["tool"] == "save_brief" and attempt["arguments"] == {"text": BRIEF}
            # read_goal reports the migrated grant to the model.
            assert (await control.read_goal(engine, "old-job"))["grants"] == ["notify"]
            assert (await control.read_goal(engine, "quiet-job"))["grants"] == []
            # A second init is a no-op instead of corrupting the upgraded schema.
            await schema.migrate(engine)
        finally:
            await script.dispose()
            await engine.dispose()

    asyncio.run(scenario())
    assert asyncio.run(inspect_database(database, drift)) == []
    assert asyncio.run(inspect_database(database, revision_of)) == head()


@pytest.mark.integration
@pytest.mark.untraced
def test_untracked_database_that_is_not_the_baseline_is_refused(database):
    """Stamping only makes sense when the tables really are revision 0001."""

    async def scenario():
        engine = create_async_engine(database)
        script = create_async_engine(database, isolation_level="AUTOCOMMIT")
        try:
            await run_script(script, OLD_SCHEMA)
            await run_script(script, "ALTER TABLE agent_goals DROP COLUMN allow_notify")
            with pytest.raises(ValueError, match="allow_notify"):
                await schema.migrate(engine)
            # Nothing was stamped, so a later run sees the same database.
            assert await inspect_database(database, revision_of) is None
        finally:
            await script.dispose()
            await engine.dispose()

    asyncio.run(scenario())


APPROVALS_AT_0004 = """
INSERT INTO agent_jobs (id, request_key, prompt, due_at, status, attempts)
VALUES ('paused-job', 'k1', 'p', now(), 'waiting_approval', 1),
       ('finished-job', 'k2', 'p', now(), 'completed', 1);
INSERT INTO agent_paused_runs (job_id, state) VALUES ('paused-job', 'saved-run-state');
INSERT INTO agent_approvals (id, job_id, call_id, tool, arguments, arguments_hash, decision)
VALUES ('a-denied', 'paused-job', 'call_1', 'save_brief', '{}', 'h', 'denied'),
       ('a-pending', 'paused-job', 'call_2', 'save_brief', '{}', 'h', 'pending'),
       ('a-old-1', 'finished-job', 'call_1', 'save_brief', '{}', 'h', 'approved'),
       ('a-old-2', 'finished-job', 'call_2', 'save_brief', '{}', 'h', 'denied');
"""


@pytest.mark.integration
def test_approvals_saved_before_0005_resume_under_one_pause(database):
    """A run paused before the upgrade keeps its decisions; finished pauses get their own id."""

    async def scenario():
        engine = create_async_engine(database)
        script = create_async_engine(database, isolation_level="AUTOCOMMIT")
        try:
            await run_script(script, "DROP SCHEMA public CASCADE; CREATE SCHEMA public;")

            def to_0004(connection):
                command.upgrade(schema.config(connection), "0004")

            async with engine.begin() as connection:
                await connection.run_sync(to_0004)
            await run_script(script, APPROVALS_AT_0004)
            await schema.migrate(engine)

            state = await control.inspect_state(engine)
            pause = {row["id"]: row["pause_id"] for row in state["agent_approvals"]}
            resume = await store.paused_run(engine, "paused-job")
            assert resume is not None
            assert resume.decided_by_call_id == {
                "call_1": OperatorDecision(approval_id="a-denied", approved=False)
            }
            assert pause["a-denied"] == pause["a-pending"] != pause["a-old-1"]
            assert pause["a-old-1"] == pause["a-old-2"]
            assert [row["id"] for row in await control.list_approvals(engine)] == ["a-pending"]
        finally:
            await script.dispose()
            await engine.dispose()

    asyncio.run(scenario())
    assert asyncio.run(inspect_database(database, drift)) == []
    assert asyncio.run(inspect_database(database, revision_of)) == head()


SKILLS_AT_0011 = """
INSERT INTO agent_plugins (name, enabled, written_by_job, created_at)
VALUES ('report', true, 'job-1', '2026-12-31T10:00:00Z'),
       ('travel', false, NULL, '2026-12-30T10:00:00Z');
INSERT INTO agent_skills (plugin, name, description)
VALUES ('report', 'report', 'r'), ('travel', 'plan', 'p'), ('travel', 'pack', 'p');
INSERT INTO agent_skill_files (plugin, skill, path, content)
VALUES ('report', 'report', 'SKILL.md', 'one'), ('travel', 'plan', 'SKILL.md', 'two'),
       ('travel', 'pack', 'SKILL.md', 'three');
"""


@pytest.mark.integration
def test_skills_saved_before_0012_become_version_1_in_use(database):
    """They keep their files and author, and going down again keeps the version in use."""

    async def scenario():
        engine = create_async_engine(database)
        script = create_async_engine(database, isolation_level="AUTOCOMMIT")

        async def move(change, revision):
            async with engine.begin() as connection:
                await connection.run_sync(
                    lambda sync: change(schema.config(sync), revision),
                )

        try:
            await run_script(script, "DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
            await move(command.upgrade, "0011")
            await run_script(script, SKILLS_AT_0011)
            await move(command.upgrade, "0012")

            report, travel = await plugins.listing(engine)
            [saved] = report["skills"]
            assert (saved["using"], len(saved["versions"])) == (1, 1)
            assert saved["versions"][0]["written_by_job"] == "job-1"
            assert saved["versions"][0]["created_at"] == report["created_at"]
            assert [skill["versions"][0]["written_by_job"] for skill in travel["skills"]] == [
                None,
                None,
            ]
            [offered] = await plugins.SkillLibrary(engine).index()
            assert await plugins.SkillLibrary(engine).files(offered) == {"SKILL.md": b"one"}

            update = {"name": "report", "update": True, "description": "r", "instructions": "new"}
            await plugins.propose(engine, "job-2", update)
            await plugins.use(engine, "report", 2)
            await move(command.downgrade, "0011")
            await move(command.upgrade, "0012")
            files = await plugins.show(engine, "report")
            assert files["report/SKILL.md"].endswith(b"new\n")
            assert len(await plugins.show(engine, "travel")) == 2
            [saved] = (await plugins.listing(engine))[0]["skills"]
            assert saved["versions"][0]["written_by_job"] == "job-2"
        finally:
            await script.dispose()
            await engine.dispose()

    asyncio.run(scenario())
    assert asyncio.run(inspect_database(database, drift)) == []
