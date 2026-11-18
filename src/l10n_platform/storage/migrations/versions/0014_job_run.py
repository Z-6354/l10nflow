"""Bind translation jobs to the run that started them."""

import sqlalchemy as sa
from alembic import op

revision = "0014_job_run"
down_revision = "0013_release_lock"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("translation_jobs") as batch:
        batch.add_column(sa.Column("run_id", sa.String(length=36), nullable=True))
        batch.create_foreign_key("fk_translation_jobs_run_id", "runs", ["run_id"], ["id"])


def downgrade():
    raise RuntimeError("Restore a reviewed backup; translation job history must be preserved")
