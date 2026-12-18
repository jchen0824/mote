"""plain task effects: effects of a job with no goal

Revision: 0004
Previous: 0003

A plain task, a job the operator enqueued with no goal binding, may call registry
tools. Its effects have no goal and no revision, so both columns become nullable,
and a check keeps them set or empty together. Existing rows all have both.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("agent_effects", "goal_id", existing_type=sa.String(), nullable=True)
    op.alter_column("agent_effects", "revision", existing_type=sa.Integer(), nullable=True)
    op.create_check_constraint(
        "agent_effects_goal_revision_check",
        "agent_effects",
        "(goal_id IS NULL) = (revision IS NULL)",
    )


def downgrade() -> None:
    raise NotImplementedError(
        "Revision 0004 cannot be reversed without losing records: effects of plain "
        "tasks have no goal or revision, which 0003 cannot represent. Restore a backup "
        "taken before the upgrade instead."
    )
