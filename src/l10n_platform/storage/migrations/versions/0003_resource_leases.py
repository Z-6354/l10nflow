"""Persistent resource leases for remote credential refresh outside SQLite write transactions."""

import sqlalchemy as sa
from alembic import op

revision = "0003_resource_leases"
down_revision = "0002_m1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "leases",
        sa.Column("resource_key", sa.String(length=128), nullable=False),
        sa.Column("owner", sa.String(length=36), nullable=False),
        sa.Column("token", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("resource_key"),
    )


def downgrade():
    raise RuntimeError("Restore a reviewed backup; resource fencing history must be preserved")
