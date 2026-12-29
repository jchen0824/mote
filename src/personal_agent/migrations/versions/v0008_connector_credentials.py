"""connectors: store credentials, encrypted by the host

Revision: 0008
Previous: 0007

A new table only. Connectors that name a host variable keep reading it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_connector_credentials",
        sa.Column("connector", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("sealed", sa.LargeBinary(), nullable=False),
        sa.Column(
            "saved_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["connector"], ["agent_connectors.name"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("connector", "key"),
    )


def downgrade() -> None:
    raise NotImplementedError(
        "Revision 0008 cannot be reversed without losing the stored credentials. Restore a "
        "backup taken before the upgrade instead."
    )
