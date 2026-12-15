"""tool grants: per-tool permission and server-derived effect identity

Revision: 0002
Previous: 0001

Moves permission out of `agent_goals.allow_notify` into `agent_grants`, one row per
tool and per goal or every goal, and keys an effect by an idempotency key the host
derives instead of by (goal, revision, kind). Effects and attempts record the tool
name, its JSON arguments, and the result of an external call.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDITED = ("agent_effects", "agent_action_attempts")


def upgrade() -> None:
    op.create_table(
        "agent_grants",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tool", sa.String(), nullable=False),
        # A NULL goal is a grant for every goal; the operator writes both kinds.
        sa.Column("goal_id", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["goal_id"], ["agent_goals.id"], name="agent_grants_goal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="agent_grants_pkey"),
        sa.UniqueConstraint(
            "tool",
            "goal_id",
            name="agent_grants_tool_goal_id_key",
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.execute(
        "INSERT INTO agent_grants (id, tool, goal_id) "
        "SELECT gen_random_uuid()::text, 'notify', id FROM agent_goals WHERE allow_notify"
    )
    op.drop_column("agent_goals", "allow_notify")

    for table in AUDITED:
        op.alter_column(table, "kind", new_column_name="tool", existing_type=sa.String())
        op.alter_column(
            table,
            "text",
            new_column_name="arguments",
            existing_type=sa.Text(),
            type_=postgresql.JSONB(),
            postgresql_using="jsonb_build_object('text', text)",
        )
        # Local built-ins have no separate return value; an external call records one.
        op.add_column(table, sa.Column("result", postgresql.JSONB(), nullable=True))

    # The old key allowed one effect per goal, revision and kind. The host now derives
    # the key, so a tool whose spec dedupes by arguments can record several effects.
    op.drop_constraint("agent_effects_goal_id_revision_kind_key", "agent_effects", type_="unique")
    op.add_column("agent_effects", sa.Column("idempotency_key", sa.String(), nullable=True))
    op.execute(
        "UPDATE agent_effects SET idempotency_key = goal_id || ':' || revision || ':' || tool"
    )
    op.alter_column("agent_effects", "idempotency_key", existing_type=sa.String(), nullable=False)
    op.create_unique_constraint(
        "agent_effects_idempotency_key_key", "agent_effects", ["idempotency_key"]
    )


def downgrade() -> None:
    raise NotImplementedError(
        "Revision 0002 cannot be reversed without losing records. The new schema "
        "holds rows that 0001 cannot represent: several effects for one goal, "
        "revision and tool; arguments and results that are not a single text field; "
        "and grants that cover every goal rather than one. Restore a backup taken "
        "before the upgrade instead."
    )
