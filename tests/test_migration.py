"""The one-off grants migration must keep an existing goal working.

`create_all` never alters a table, so a database created before MOT-16 is upgraded by
`scripts/migrate_tool_grants.sql`. This test rebuilds that older schema with the DDL
SQLAlchemy emitted at commit 1f63d30, migrates it, and then drives the migrated goal
through the current executor.
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control
from personal_agent.tools import BUILTIN_SPECS

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/migrate_tool_grants.sql"
DAY = datetime(2030, 1, 1, 2, tzinfo=UTC)  # 10:00 Singapore, before the meeting.
BRIEF = "Status\nMaterials pending."
OLD_SCHEMA = """
DROP TABLE IF EXISTS agent_action_attempts, agent_effects, agent_events,
    agent_event_jobs, agent_grants, agent_goals CASCADE;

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


async def run_script(engine, script):
    """Run a multi-statement script through asyncpg, as psql would."""
    async with engine.connect() as connection:
        raw = await connection.get_raw_connection()
        await raw.driver_connection.execute(script)


@pytest.mark.integration
def test_migrated_goal_keeps_its_notify_grant(database):
    async def scenario():
        engine = create_async_engine(database)
        script = create_async_engine(database, isolation_level="AUTOCOMMIT")
        try:
            await run_script(script, OLD_SCHEMA)
            await run_script(script, SCRIPT.read_text())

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
            # Running the script again is refused instead of corrupting the new schema.
            with pytest.raises(Exception, match="already migrated"):
                await run_script(script, SCRIPT.read_text())
        finally:
            await script.dispose()
            await engine.dispose()

    asyncio.run(scenario())
