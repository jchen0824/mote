"""written skills: record the job that wrote a skill

Revision: 0011
Previous: 0010

One nullable column. Plugins that exist were all added by the operator, so NULL is right for them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_plugins", sa.Column("written_by_job", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_plugins", "written_by_job")
