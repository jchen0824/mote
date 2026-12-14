-- Move per-tool permission from agent_goals.allow_notify to the agent_grants table,
-- and key effects by a server-derived idempotency key instead of (goal, revision, kind).
-- create_all never alters an existing table, so run this once against a database
-- created before MOT-16:
--
--   psql "$DATABASE_URL" -f scripts/migrate_tool_grants.sql
--
-- It runs in one transaction. A second run changes nothing and reports why.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'agent_goals' AND column_name = 'allow_notify'
    ) THEN
        RAISE EXCEPTION 'agent_goals.allow_notify is gone; this database is already migrated';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS agent_grants (
    id VARCHAR NOT NULL,
    tool VARCHAR NOT NULL,
    goal_id VARCHAR,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE NULLS NOT DISTINCT (tool, goal_id),
    FOREIGN KEY(goal_id) REFERENCES agent_goals (id)
);

INSERT INTO agent_grants (id, tool, goal_id)
SELECT gen_random_uuid()::text, 'notify', id FROM agent_goals WHERE allow_notify
ON CONFLICT DO NOTHING;

ALTER TABLE agent_goals DROP COLUMN allow_notify;

-- Effects: the audited call is now a tool name with JSON arguments and a unique key.
ALTER TABLE agent_effects RENAME COLUMN kind TO tool;
ALTER TABLE agent_effects RENAME COLUMN text TO arguments;
ALTER TABLE agent_effects
    ALTER COLUMN arguments TYPE jsonb USING jsonb_build_object('text', arguments);
ALTER TABLE agent_effects ADD COLUMN result jsonb;
ALTER TABLE agent_effects ADD COLUMN idempotency_key VARCHAR;
UPDATE agent_effects SET idempotency_key = goal_id || ':' || revision || ':' || tool;
ALTER TABLE agent_effects ALTER COLUMN idempotency_key SET NOT NULL;

-- Drop the old (goal_id, revision, kind) uniqueness whatever PostgreSQL named it.
DO $$
DECLARE stale text;
BEGIN
    FOR stale IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'agent_effects'::regclass AND contype = 'u'
    LOOP
        EXECUTE format('ALTER TABLE agent_effects DROP CONSTRAINT %I', stale);
    END LOOP;
END $$;

ALTER TABLE agent_effects ADD UNIQUE (idempotency_key);

ALTER TABLE agent_action_attempts RENAME COLUMN kind TO tool;
ALTER TABLE agent_action_attempts RENAME COLUMN text TO arguments;
ALTER TABLE agent_action_attempts
    ALTER COLUMN arguments TYPE jsonb USING jsonb_build_object('text', arguments);
ALTER TABLE agent_action_attempts ADD COLUMN result jsonb;

COMMIT;
