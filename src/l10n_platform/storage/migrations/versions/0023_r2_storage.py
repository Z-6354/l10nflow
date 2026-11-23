"""Track optional R2 object storage locations."""

import sqlalchemy as sa
from alembic import op

revision = "0023_r2_storage"
down_revision = "0022_release_platform_scope"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("artifacts") as batch:
        batch.add_column(
            sa.Column(
                "storage_backend", sa.String(length=16), nullable=False, server_default="local"
            )
        )
        batch.add_column(sa.Column("storage_key", sa.String(length=512), nullable=True))


def downgrade():
    with op.batch_alter_table("artifacts") as batch:
        batch.drop_column("storage_key")
        batch.drop_column("storage_backend")
