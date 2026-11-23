"""Add one-time R2 upload tickets."""

import sqlalchemy as sa
from alembic import op

revision = "0024_r2_upload_tickets"
down_revision = "0023_r2_storage"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "r2_upload_tickets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("run_id", sa.String(36), nullable=False),
        sa.Column("candidate_sha", sa.String(40), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False, unique=True),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("used_at", sa.Integer()),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
    )


def downgrade():
    op.drop_table("r2_upload_tickets")
