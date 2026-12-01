"""Consolidate build targets without retargeting existing runs or repository intents."""

import sqlalchemy as sa
from alembic import op

revision = "0026_shared_build_repository"
down_revision = "0025_android_repository"
branch_labels = None
depends_on = None

PLATFORMS = ("windows", "linux", "web", "android")


def upgrade():
    op.add_column("projects", sa.Column("build_repository", sa.JSON(), nullable=True))
    op.add_column("projects", sa.Column("legacy_build_repositories", sa.JSON(), nullable=True))
    old_columns = [sa.column(f"{platform}_repository", sa.JSON()) for platform in PLATFORMS]
    projects = sa.table(
        "projects", sa.column("id"), sa.column("legacy_build_repositories", sa.JSON()), *old_columns
    )
    db = op.get_bind()
    for row in db.execute(sa.select(projects.c.id, *old_columns)).all():
        bindings = {
            platform: value
            for platform, value in zip(PLATFORMS, row[1:], strict=True)
            if value is not None
        }
        if bindings:
            db.execute(
                projects.update()
                .where(projects.c.id == row.id)
                .values(legacy_build_repositories=bindings)
            )
    # SQLite supports native DROP COLUMN. Avoid recreating a parent table referenced by FKs.
    for column in old_columns:
        op.drop_column("projects", column.name)


def downgrade():
    raise RuntimeError("Restore a reviewed backup to downgrade shared build repository bindings")
