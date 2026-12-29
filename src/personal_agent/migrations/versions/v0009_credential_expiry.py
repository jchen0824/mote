"""connectors: let a stored credential expire

Revision: 0009
Previous: 0008

A browser sign-in saves short-lived values while it waits for the operator. Tokens saved
before this revision have no expiry here, and neither do later ones.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "agent_connector_credentials",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_connector_credentials", "expires_at")
