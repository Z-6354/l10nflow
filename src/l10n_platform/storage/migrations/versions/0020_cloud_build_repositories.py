"""Persist the independent Web and Linux Actions repository identities."""

import sqlalchemy as sa
from alembic import op

revision = "0020_cloud_build_repositories"
down_revision = "0019_upstream_platform_runs"
branch_labels = None
depends_on = None


def upgrade():
    for platform in ("web", "linux"):
        op.add_column("projects", sa.Column(f"{platform}_repository", sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError("Restore a reviewed backup to downgrade")
