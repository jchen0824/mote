"""approvals: pause a run before a tool call until the operator decides

Revision: 0003
Previous: 0002

A job whose run reaches a tool with approval="always" waits in `waiting_approval`.
`agent_paused_runs` keeps the saved SDK run state for that job, and `agent_approvals`
keeps one request per paused tool call with the operator's decision.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_paused_runs",
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column(
            "saved_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["agent_jobs.id"], name="agent_paused_runs_job_id_fkey"
        ),
        sa.PrimaryKeyConstraint("job_id", name="agent_paused_runs_pkey"),
    )
    op.create_table(
        "agent_approvals",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("call_id", sa.String(), nullable=False),
        sa.Column("tool", sa.String(), nullable=False),
        sa.Column("arguments", postgresql.JSONB(), nullable=False),
        sa.Column("arguments_hash", sa.String(), nullable=False),
        sa.Column("decision", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["agent_jobs.id"], name="agent_approvals_job_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="agent_approvals_pkey"),
        sa.UniqueConstraint("job_id", "call_id", name="agent_approvals_job_id_call_id_key"),
    )


def downgrade() -> None:
    op.drop_table("agent_approvals")
    op.drop_table("agent_paused_runs")
