"""connectors: save the tool definitions the operator accepted

Revision: 0007
Previous: 0006

A connector enabled before this revision has none saved, so its tools are withheld until
the operator runs `connector enable` again and sees what they accept.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "agent_connectors",
        sa.Column("definitions", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_connectors", "definitions")
