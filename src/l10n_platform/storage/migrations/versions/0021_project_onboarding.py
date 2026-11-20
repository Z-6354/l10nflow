"""Persist the approved onboarding policy."""

import sqlalchemy as sa
from alembic import op

revision = "0021_project_onboarding"
down_revision = "0020_cloud_build_repositories"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("projects", sa.Column("onboarding", sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError("Restore a reviewed backup to downgrade")
