"""Remember immutable upstream release identities for scheduled delivery."""

import sqlalchemy as sa
from alembic import op

revision = "0017_upstream_releases"
down_revision = "0016_schedule_wake"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "upstream_releases",
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), primary_key=True),
        sa.Column("github_release_id", sa.Integer(), primary_key=True),
        sa.Column("repository", sa.String(201), nullable=False),
        sa.Column("tag", sa.String(255), nullable=False),
        sa.Column("commit_sha", sa.String(40), nullable=False),
        sa.Column("discovered_at", sa.Integer(), nullable=False),
        sa.Column("localization_run_id", sa.String(36), sa.ForeignKey("runs.id")),
    )
    op.create_index(
        "ix_upstream_releases_project_repository_tag",
        "upstream_releases",
        ["project_id", "repository", "tag"],
    )


def downgrade():
    raise RuntimeError("Restore a reviewed backup to downgrade")
