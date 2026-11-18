"""Unique parent key required by translation provenance foreign key."""

from alembic import op

revision = "0005_m2_translation_key"
down_revision = "0004_m2"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("translations") as batch:
        batch.create_unique_constraint("uq_translations_project_id", ["project_id", "id"])


def downgrade():
    raise RuntimeError("Restore a reviewed backup; translation history must be preserved")
