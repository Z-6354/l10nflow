"""Add Android hosted build repository binding."""

import sqlalchemy as sa
from alembic import op

revision = "0025_android_repository"
down_revision = "0024_r2_upload_tickets"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("android_repository", sa.JSON(), nullable=True))


def downgrade():
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("android_repository")
