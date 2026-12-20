"""approval pauses: each pause gets its own approvals, keyed by Mote's UUID

Revision: 0005
Previous: 0004

An approval's primary key is the UUID Mote makes for it, and the operator approves or
denies that id. Until now `_pause` upserted on `(job_id, call_id)`, so a model provider
that repeated a call id within a job turned a denied approval back to pending. Each
pause now gets a `pause_id`, stored on the saved run and on every approval it asks
for, and the provider's call id is unique only within one pause.

Existing rows: a job's saved run gets a new pause id, and every approval of that job
joins it, so a run paused before this upgrade resumes with the decisions it had.
Approvals of jobs with no saved run belong to finished pauses; each such job gets one
pause id of its own.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_paused_runs", sa.Column("pause_id", sa.String(), nullable=True))
    op.execute("UPDATE agent_paused_runs SET pause_id = gen_random_uuid()::text")
    op.alter_column("agent_paused_runs", "pause_id", existing_type=sa.String(), nullable=False)

    op.add_column("agent_approvals", sa.Column("pause_id", sa.String(), nullable=True))
    op.execute(
        "UPDATE agent_approvals AS a SET pause_id = p.pause_id "
        "FROM agent_paused_runs AS p WHERE p.job_id = a.job_id"
    )
    op.execute(
        "UPDATE agent_approvals AS a SET pause_id = finished.pause_id "
        "FROM (SELECT job_id, gen_random_uuid()::text AS pause_id "
        "FROM agent_approvals WHERE pause_id IS NULL GROUP BY job_id) AS finished "
        "WHERE a.job_id = finished.job_id AND a.pause_id IS NULL"
    )
    op.alter_column("agent_approvals", "pause_id", existing_type=sa.String(), nullable=False)
    op.drop_constraint("agent_approvals_job_id_call_id_key", "agent_approvals", type_="unique")
    op.create_unique_constraint(
        "agent_approvals_pause_id_call_id_key", "agent_approvals", ["pause_id", "call_id"]
    )


def downgrade() -> None:
    raise NotImplementedError(
        "Revision 0005 cannot be reversed without losing records: a job may hold two "
        "approvals for one provider call id from different pauses, which 0004's unique "
        "(job_id, call_id) cannot represent. Restore a backup taken before the upgrade."
    )
