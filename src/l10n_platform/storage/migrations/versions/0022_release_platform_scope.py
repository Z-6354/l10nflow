"""Add platform scope to release version sequences."""
# ruff: noqa: E501

import sqlalchemy as sa
from alembic import op

revision = "0022_release_platform_scope"
down_revision = "0021_project_onboarding"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        connection.exec_driver_sql("ALTER TABLE releases RENAME TO releases_old")
        connection.exec_driver_sql(
            """CREATE TABLE releases (id VARCHAR(36) NOT NULL PRIMARY KEY, project_id VARCHAR(36) NOT NULL REFERENCES projects(id), platform VARCHAR(16) NOT NULL DEFAULT 'legacy', version VARCHAR(32) NOT NULL, source_sha VARCHAR(64), source_tag VARCHAR(64), state VARCHAR NOT NULL, release_lock JSON, created_at INTEGER NOT NULL, published_at INTEGER, CONSTRAINT uq_releases_project_platform_version UNIQUE(project_id, platform, version), CONSTRAINT uq_releases_project_id UNIQUE(project_id, id))"""
        )
        connection.exec_driver_sql(
            """INSERT INTO releases (id, project_id, platform, version, source_sha, source_tag, state, release_lock, created_at, published_at) SELECT id, project_id, 'legacy', version, source_sha, source_tag, state, release_lock, created_at, published_at FROM releases_old"""
        )
        connection.exec_driver_sql("PRAGMA writable_schema=ON")
        connection.exec_driver_sql(
            "UPDATE sqlite_schema SET sql = replace(sql, 'releases_old', 'releases') WHERE sql LIKE '%releases_old%'"
        )
        connection.exec_driver_sql("PRAGMA writable_schema=OFF")
        connection.exec_driver_sql("DROP TABLE releases_old")
        connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    else:
        with op.batch_alter_table("releases") as batch:
            batch.add_column(
                sa.Column("platform", sa.String(length=16), nullable=False, server_default="legacy")
            )
            batch.drop_constraint("uq_releases_project_id_version", type_="unique")
            batch.create_unique_constraint(
                "uq_releases_project_platform_version", ["project_id", "platform", "version"]
            )
    rows = connection.execute(
        sa.text("SELECT id, release_lock FROM releases WHERE platform = 'legacy'")
    )
    for row in rows:
        lock = row.release_lock or ""
        platform = "legacy"
        for candidate in ("windows", "linux", "web", "android"):
            if f'"{candidate}_website"' in lock or f'"{candidate}_build"' in lock:
                platform = candidate
                break
        connection.execute(
            sa.text("UPDATE releases SET platform = :platform WHERE id = :id"),
            {"platform": platform, "id": row.id},
        )
    connection.execute(
        sa.text("UPDATE releases SET platform = 'windows' WHERE platform = 'legacy'")
    )


def downgrade():
    raise RuntimeError("release platform scope is irreversible")
