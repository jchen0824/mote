"""baseline: jobs, goals, event bindings, events, effects, attempts

Revision: 0001
Previous: None

The schema `create_all` built before per-tool grants existed. Constraint names are
spelled out because they are the names PostgreSQL gave databases created that way,
and revision 0002 drops one of them by name.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "agent_action_attempts",
    "agent_effects",
    "agent_events",
    "agent_event_jobs",
    "agent_goals",
    "agent_jobs",
)


def upgrade() -> None:
    op.create_table(
        "agent_jobs",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("request_key", sa.String(), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="agent_jobs_pkey"),
        sa.UniqueConstraint("request_key", name="agent_jobs_request_key_key"),
    )
    op.create_table(
        "agent_goals",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("resource_id", sa.String(), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column("headings", postgresql.JSONB(), nullable=False),
        sa.Column("allow_notify", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="agent_goals_pkey"),
    )
    op.create_table(
        "agent_event_jobs",
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("goal_id", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["goal_id"], ["agent_goals.id"], name="agent_event_jobs_goal_id_fkey"
        ),
        sa.ForeignKeyConstraint(["job_id"], ["agent_jobs.id"], name="agent_event_jobs_job_id_fkey"),
        sa.PrimaryKeyConstraint("job_id", name="agent_event_jobs_pkey"),
    )
    op.create_table(
        "agent_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("goal_id", sa.String(), nullable=False),
        sa.Column("event_key", sa.String(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("decision", sa.String(), nullable=False),
        sa.Column("job_id", sa.String(), nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["goal_id"], ["agent_goals.id"], name="agent_events_goal_id_fkey"),
        sa.ForeignKeyConstraint(["job_id"], ["agent_jobs.id"], name="agent_events_job_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="agent_events_pkey"),
        sa.UniqueConstraint("goal_id", "event_key", name="agent_events_goal_id_event_key_key"),
    )
    op.create_table(
        "agent_effects",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("goal_id", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["goal_id"], ["agent_goals.id"], name="agent_effects_goal_id_fkey"),
        sa.ForeignKeyConstraint(["job_id"], ["agent_jobs.id"], name="agent_effects_job_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="agent_effects_pkey"),
        sa.UniqueConstraint(
            "goal_id", "revision", "kind", name="agent_effects_goal_id_revision_kind_key"
        ),
    )
    op.create_table(
        "agent_action_attempts",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("effect_id", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["effect_id"], ["agent_effects.id"], name="agent_action_attempts_effect_id_fkey"
        ),
        sa.PrimaryKeyConstraint("id", name="agent_action_attempts_pkey"),
    )


def downgrade() -> None:
    for table in TABLES:
        op.drop_table(table)
