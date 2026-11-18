"""Persist locked source head and build candidate digests for release checks."""

import sqlalchemy as sa
from alembic import op

revision = "0013_release_lock"
down_revision = "0012_runs"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("head_ref", sa.String(length=128), nullable=True))
        batch.add_column(sa.Column("head_sha", sa.String(length=40), nullable=True))
    with op.batch_alter_table("artifacts") as batch:
        batch.add_column(sa.Column("candidate_sha", sa.String(length=40), nullable=True))


def downgrade():
    raise RuntimeError("Restore a reviewed backup; release locks must be preserved")
