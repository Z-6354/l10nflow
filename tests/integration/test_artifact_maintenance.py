import os
import time

import pytest

from l10n_platform.artifacts.maintenance import audit, prune
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.transactions import write_transaction


def test_artifact_audit_and_prune_only_unreferenced(app, m3):
    with write_transaction(app.state.sessions) as db:
        referenced = app.state.artifact_store.put(db, m3["project_id"], b"referenced", "web_bundle")
        referenced_path = app.state.artifact_store.path_for(referenced)
    blob_dir = app.state.settings.artifact_root / "sha256"
    orphan = blob_dir / ("f" * 64)
    orphan.write_bytes(b"orphan")
    staging = app.state.settings.artifact_root / ".staging" / "stale.tmp"
    staging.write_bytes(b"staging")
    old = time.time() - 3600
    os.utime(orphan, (old, old))
    os.utime(staging, (old, old))
    os.utime(referenced_path, (old, old))

    report = audit(app.state.artifact_store, app.state.sessions)
    assert report["artifact_rows"] == 1
    assert report["disk_blobs"] == 2
    assert report["orphan_files"] == 1
    assert report["staging_files"] == 1

    dry = prune(
        app.state.artifact_store,
        app.state.sessions,
        older_than_seconds=0,
        apply=False,
    )
    assert dry["dry_run"] is True
    assert dry["orphan_files"] == 1 and dry["staging_files"] == 1
    assert orphan.exists() and staging.exists()

    applied = prune(
        app.state.artifact_store,
        app.state.sessions,
        older_than_seconds=0,
        apply=True,
    )
    assert applied["deleted_files"] == 2
    assert not orphan.exists()
    assert not staging.exists()
    assert referenced_path.exists()


def test_artifact_store_enforces_free_space_floor(app, m3):
    app.state.artifact_store.min_free_bytes = 10**18
    with (
        pytest.raises(DomainError) as error,
        write_transaction(app.state.sessions) as db,
    ):
        app.state.artifact_store.put(db, m3["project_id"], b"payload", "web_bundle")
    assert error.value.code == "STORAGE_UNAVAILABLE"
