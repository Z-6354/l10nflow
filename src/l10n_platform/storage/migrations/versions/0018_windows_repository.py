"""Keep the per-project GitHub Windows build repository intent and identity."""

import sqlalchemy as sa
from alembic import op

revision = "0018_windows_repository"
down_revision = "0017_upstream_releases"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("projects", sa.Column("windows_repository", sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError("Restore a reviewed backup to downgrade")
