"""Track each platform dispatched for a locked upstream release."""

import sqlalchemy as sa
from alembic import op

revision = "0019_upstream_platform_runs"
down_revision = "0018_windows_repository"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "upstream_platform_runs",
        sa.Column("project_id", sa.String(36), primary_key=True),
        sa.Column("github_release_id", sa.Integer(), primary_key=True),
        sa.Column("platform", sa.String(16), primary_key=True),
        sa.Column("run_id", sa.String(36), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id", "github_release_id"],
            ["upstream_releases.project_id", "upstream_releases.github_release_id"],
        ),
        sa.ForeignKeyConstraint(["project_id", "run_id"], ["runs.project_id", "runs.id"]),
    )
    # Retry old catalog failures, which stopped before any delivery. Preserve all
    # other legacy dispatch records, including cancellations and active runs.
    op.execute("""
        INSERT INTO upstream_platform_runs (project_id, github_release_id, platform, run_id)
        SELECT DISTINCT u.project_id, u.github_release_id, platform.value, r.id
        FROM upstream_releases AS u
        JOIN runs AS r ON r.id = u.localization_run_id AND r.project_id = u.project_id
        JOIN json_each(r.spec, '$.platforms') AS platform
        WHERE platform.value IN ('web', 'windows', 'android', 'linux')
          AND NOT (r.state = 'FAILED' AND r.error_code IS 'SOURCE_CATALOG_UNAVAILABLE')
    """)


def downgrade():
    raise RuntimeError("Restore a reviewed backup to downgrade")
