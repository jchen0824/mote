"""skill versions: keep every version of a skill and mark the one in use

Revision: 0012
Previous: 0011

A skill that is saved already becomes version 1, in use. Who wrote a version is now a fact about
the version, so that column moves from the plugin to the skill.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FILES_KEY = "agent_skill_files_plugin_skill_fkey"


def upgrade() -> None:
    op.drop_constraint(FILES_KEY, "agent_skill_files", type_="foreignkey")
    for table in ("agent_skills", "agent_skill_files"):
        op.add_column(table, sa.Column("version", sa.Integer(), server_default="1", nullable=False))
        op.alter_column(table, "version", server_default=None)
        op.drop_constraint(f"{table}_pkey", table, type_="primary")
    op.create_primary_key("agent_skills_pkey", "agent_skills", ["plugin", "name", "version"])
    op.create_primary_key(
        "agent_skill_files_pkey", "agent_skill_files", ["plugin", "skill", "version", "path"]
    )
    op.create_foreign_key(
        "agent_skill_files_plugin_skill_version_fkey",
        "agent_skill_files",
        "agent_skills",
        ["plugin", "skill", "version"],
        ["plugin", "name", "version"],
        ondelete="CASCADE",
    )
    op.add_column(
        "agent_skills", sa.Column("in_use", sa.Boolean(), server_default="true", nullable=False)
    )
    op.alter_column("agent_skills", "in_use", server_default=None)
    op.add_column("agent_skills", sa.Column("written_by_job", sa.String(), nullable=True))
    op.add_column(
        "agent_skills",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE agent_skills SET written_by_job = p.written_by_job, created_at = p.created_at "
        "FROM agent_plugins p WHERE p.name = agent_skills.plugin"
    )
    op.drop_column("agent_plugins", "written_by_job")
    op.create_index(
        "agent_skills_one_in_use",
        "agent_skills",
        ["plugin", "name"],
        unique=True,
        postgresql_where=sa.text("in_use"),
    )


def downgrade() -> None:
    op.drop_index("agent_skills_one_in_use", table_name="agent_skills")
    op.add_column("agent_plugins", sa.Column("written_by_job", sa.String(), nullable=True))
    # Only the version in use fits the old tables. Its files go with the others by the cascade.
    op.execute("DELETE FROM agent_skills WHERE NOT in_use")
    op.execute(
        "UPDATE agent_plugins SET written_by_job = s.written_by_job "
        "FROM agent_skills s WHERE s.plugin = agent_plugins.name"
    )
    for column in ("created_at", "written_by_job", "in_use"):
        op.drop_column("agent_skills", column)
    op.drop_constraint(
        "agent_skill_files_plugin_skill_version_fkey", "agent_skill_files", type_="foreignkey"
    )
    for table, key in (
        ("agent_skills", ["plugin", "name"]),
        ("agent_skill_files", ["plugin", "skill", "path"]),
    ):
        op.drop_constraint(f"{table}_pkey", table, type_="primary")
        op.drop_column(table, "version")
        op.create_primary_key(f"{table}_pkey", table, key)
    op.create_foreign_key(
        FILES_KEY,
        "agent_skill_files",
        "agent_skills",
        ["plugin", "skill"],
        ["plugin", "name"],
        ondelete="CASCADE",
    )
