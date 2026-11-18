import json
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from l10n_platform.storage.db import make_engine

MIGRATIONS = (
    Path(__file__).resolve().parents[2] / "src" / "l10n_platform" / "storage" / "migrations"
)


def migration_config(engine):
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.attributes["connection"] = engine.connect()
    return config


def test_upgrade_backfills_existing_channel_head(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'upgrade.sqlite'}")
    config = migration_config(engine)
    try:
        command.upgrade(config, "0014_job_run")
    finally:
        config.attributes["connection"].close()

    now = int(time.time())
    manifest = {
        "schema_version": 1,
        "signed": {
            "sequence": 1,
            "expires_at": now + 3600,
            "artifacts": [{"id": "legacy-artifact"}],
        },
        "signatures": [],
    }
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO projects (id, slug, name, adapter_id, upstream_url, owner, "
                "repo_name, platforms, enabled, source_visibility, artifact_visibility, "
                "page_visibility, row_version, created_at) VALUES "
                "(:id, 't3code', 'T3 Code', 't3code', 'https://example.invalid/repo', "
                "'owner', 'repo', :platforms, 1, 'private', 'private', 'private', 1, :now)"
            ),
            {"id": "project-1", "platforms": json.dumps(["web"]), "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO channel_heads (project_id, platform, arch, channel, sequence, "
                "manifest_digest, manifest_json, row_version, updated_at) VALUES "
                "(:project_id, 'web', 'x64', 'stable', 1, :digest, :manifest, 1, :now)"
            ),
            {
                "project_id": "project-1",
                "digest": "sha256:" + "0" * 64,
                "manifest": json.dumps(manifest),
                "now": now,
            },
        )

    config = migration_config(engine)
    try:
        command.upgrade(config, "head")
    finally:
        config.attributes["connection"].close()

    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT sequence, expires_at, manifest_digest FROM channel_manifests "
                "WHERE project_id = 'project-1'"
            )
        ).one()
    assert row.sequence == 1
    assert row.expires_at == now + 3600
    assert row.manifest_digest == "sha256:" + "0" * 64
