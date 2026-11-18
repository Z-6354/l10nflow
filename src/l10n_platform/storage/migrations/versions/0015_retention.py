"""Track publish time and keep unexpired channel manifests for retention."""

import sqlalchemy as sa
from alembic import op

revision = "0015_retention"
down_revision = "0014_job_run"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("releases") as batch:
        batch.add_column(sa.Column("published_at", sa.Integer(), nullable=True))
    op.execute("UPDATE releases SET published_at = created_at WHERE state = 'PUBLISHED'")
    op.create_table(
        "channel_manifests",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("arch", sa.String(length=32), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("manifest_digest", sa.String(length=71), nullable=False),
        sa.Column("manifest_json", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id",
            "platform",
            "arch",
            "channel",
            "sequence",
            name="uq_channel_manifests_sequence",
        ),
    )
    op.create_index(
        "ix_channel_manifests_project_expiry",
        "channel_manifests",
        ["project_id", "expires_at"],
    )


def downgrade():
    raise RuntimeError("Restore a reviewed backup; issued channel manifests must be preserved")
