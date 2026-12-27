"""Record what each job did in a test database, for formal/approval-flow/check_traces.py.

The app knows nothing about this. The `database` fixture adds PostgreSQL triggers to the
database it creates. As a transaction commits, they write to `trace.steps` the state it
leaves each job in and each tool call it audited. A transaction that never commits leaves
nothing, and a worker the test starts as a separate process is recorded like any other.
"""

import json

from sqlalchemy import text

from personal_agent import control
from personal_agent.store import arguments_hash

TRIGGERS = (
    "CREATE SCHEMA trace",
    # One row per job and transaction, however many tables it changed, and one per call.
    """
    CREATE TABLE trace.steps (
        position bigserial PRIMARY KEY,
        transaction xid8 NOT NULL,
        job_id text NOT NULL,
        attempt_id text,
        line jsonb NOT NULL,
        UNIQUE NULLS NOT DISTINCT (transaction, job_id, attempt_id)
    )
    """,
    """
    CREATE FUNCTION trace.job_state(job text) RETURNS jsonb LANGUAGE sql AS $$
        SELECT jsonb_build_object(
            'job_id', job,
            'session', pg_backend_pid(),
            'attempts', attempts,
            'error', error,
            'status', status,
            'saved_pause_id', (SELECT pause_id FROM agent_paused_runs WHERE job_id = job),
            'approvals', (
                SELECT coalesce(jsonb_agg(jsonb_build_object(
                    'id', id, 'pause_id', pause_id, 'call_id', call_id, 'tool', tool,
                    'arguments_hash', arguments_hash, 'decision', decision)), '[]')
                FROM agent_approvals WHERE job_id = job
            )
        )
        FROM agent_jobs WHERE id = job
    $$
    """,
    # The trigger's argument names the column that holds the job's id.
    """
    CREATE FUNCTION trace.record_job() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE job text := to_jsonb(coalesce(NEW, OLD)) ->> TG_ARGV[0];
    BEGIN
        INSERT INTO trace.steps (transaction, job_id, line)
        SELECT pg_current_xact_id(), job, state FROM trace.job_state(job) state
        WHERE state IS NOT NULL
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END $$
    """,
    # decide_approval audits a denial here too; that step is the decision, not a call.
    """
    CREATE FUNCTION trace.record_call() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO trace.steps (transaction, job_id, attempt_id, line)
        SELECT pg_current_xact_id(), NEW.job_id, NEW.id, state || jsonb_build_object('call',
            jsonb_build_object('tool', NEW.tool, 'outcome', NEW.outcome)
            || coalesce(nullif(current_setting('trace.call', true), '')::jsonb, '{}'))
        FROM trace.job_state(NEW.job_id) state
        WHERE state IS NOT NULL AND NEW.outcome <> 'denied_by_operator';
        RETURN NULL;
    END $$
    """,
    # Deferred triggers run at the commit, so they see the state the transaction leaves.
    *(
        f"""
        CREATE CONSTRAINT TRIGGER trace_job AFTER INSERT OR UPDATE OR DELETE ON {table}
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION trace.record_job({key})
        """
        for table, key in (
            ("agent_jobs", "id"),
            ("agent_paused_runs", "job_id"),
            ("agent_approvals", "job_id"),
        )
    ),
    """
    CREATE CONSTRAINT TRIGGER trace_call AFTER INSERT ON agent_action_attempts
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION trace.record_call()
    """,
)


async def install(engine):
    async with engine.begin() as connection:
        for statement in TRIGGERS:
            await connection.exec_driver_sql(statement)


async def recorded(engine):
    """Every step as one JSON line, in the order the steps happened."""
    async with engine.connect() as connection:
        lines = await connection.scalars(text("SELECT line FROM trace.steps ORDER BY position"))
        return "".join(json.dumps(line) + "\n" for line in lines)


def note_approvals(monkeypatch):
    """Tell the call trigger which approval a call was handed, which no table holds.

    The setting lasts for the call's own transaction. A call made in a separate process,
    or refused as malformed before `_decide`, is recorded without it.
    """
    decide = control._decide

    async def noted(connection, job_id, spec, arguments, now, executor, validate, approval_id):
        call = {
            "needs_approval": spec.approval == "always",
            "approval_id": approval_id,
            "arguments_hash": arguments_hash(arguments),
        }
        await connection.execute(
            text("SELECT set_config('trace.call', :call, true)"), {"call": json.dumps(call)}
        )
        return await decide(
            connection, job_id, spec, arguments, now, executor, validate, approval_id
        )

    monkeypatch.setattr(control, "_decide", noted)
