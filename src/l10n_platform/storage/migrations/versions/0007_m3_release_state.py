"""Allow release state transitions; keep deletion and template bodies immutable."""

from alembic import op

revision = "0007_m3_release_state"
down_revision = "0006_m3"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("DROP TRIGGER IF EXISTS immutable_releases_update")


def downgrade():
    raise RuntimeError("Restore a reviewed backup; release records must be preserved")
