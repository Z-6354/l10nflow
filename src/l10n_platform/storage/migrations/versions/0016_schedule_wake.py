"""Persist a coalesced webhook wake for an in-flight discovery."""

import sqlalchemy as sa
from alembic import op

revision = "0016_schedule_wake"
down_revision = "0015_retention"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "project_schedules",
        sa.Column("wake_pending", sa.Boolean(), nullable=False, server_default="0"),
    )


def downgrade():
    raise RuntimeError("Restore a reviewed backup to downgrade")
