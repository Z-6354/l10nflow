"""Fencing token for scheduler claims."""

import sqlalchemy as sa
from alembic import op

revision = "0011_scheduler_lease"
down_revision = "0010_schedules"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("project_schedules") as batch:
        batch.add_column(sa.Column("lease_token", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    raise RuntimeError("Restore a reviewed backup; scheduler fencing must be preserved")
