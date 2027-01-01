"""plugins: store skills the operator adds

Revision: 0010
Previous: 0009

New tables only.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_plugins",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("version", sa.String(), nullable=True),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_table(
        "agent_skills",
        sa.Column("plugin", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["plugin"], ["agent_plugins.name"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("plugin", "name"),
    )
    op.create_table(
        "agent_skill_files",
        sa.Column("plugin", sa.String(), nullable=False),
        sa.Column("skill", sa.String(), nullable=False),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(
            ["plugin", "skill"], ["agent_skills.plugin", "agent_skills.name"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("plugin", "skill", "path"),
    )


def downgrade() -> None:
    op.drop_table("agent_skill_files")
    op.drop_table("agent_skills")
    op.drop_table("agent_plugins")
