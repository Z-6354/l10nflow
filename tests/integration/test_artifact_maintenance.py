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
    staging = app.state.settings.artifact_root / ".staging" / ("a" * 32 + ".tmp")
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


def test_prune_ignores_non_owned_staging_files(app, m3):
    staging_root = app.state.settings.artifact_root / ".staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    notes = staging_root / "notes.txt"
    notes.write_text("keep", encoding="utf-8")
    old = time.time() - 3600
    os.utime(notes, (old, old))
    report = audit(app.state.artifact_store, app.state.sessions)
    assert report["staging_files"] == 0
    result = prune(
        app.state.artifact_store,
        app.state.sessions,
        older_than_seconds=0,
        apply=True,
    )
    assert result["deleted_files"] == 0
    assert notes.exists()


def test_prune_refuses_symlinked_staging_root(app, m3, tmp_path):
    with write_transaction(app.state.sessions) as db:
        app.state.artifact_store.put(db, m3["project_id"], b"payload", "web_bundle")
    staging = app.state.settings.artifact_root / ".staging"
    external = tmp_path / "external-staging"
    external.mkdir()
    notes = external / "notes.txt"
    notes.write_text("keep", encoding="utf-8")
    staging.rmdir()
    staging.symlink_to(external, target_is_directory=True)
    with pytest.raises(DomainError) as error:
        audit(app.state.artifact_store, app.state.sessions)
    assert error.value.code == "STORAGE_INVALID"
    with pytest.raises(DomainError):
        prune(
            app.state.artifact_store,
            app.state.sessions,
            older_than_seconds=0,
            apply=True,
        )
    assert notes.exists()


def test_prune_apply_waits_for_writer_and_keeps_referenced_blob(app, m3):
    import threading

    from l10n_platform.storage.models import Artifact

    root = app.state.settings.artifact_root
    blob_name = "e" * 64
    (root / "sha256").mkdir(parents=True, exist_ok=True)
    blob = root / "sha256" / blob_name
    blob.write_bytes(b"concurrent")
    old = time.time() - 3600
    os.utime(blob, (old, old))
    started, release = threading.Event(), threading.Event()
    result = {}

    def writer():
        with write_transaction(app.state.sessions) as db:
            db.add(
                Artifact(
                    project_id=m3["project_id"],
                    kind="web_bundle",
                    sha256=blob_name,
                    size=10,
                    storage_ref=f"sha256/{blob_name}",
                    visibility="private",
                    created_at=int(time.time()),
                )
            )
            db.flush()
            started.set()
            release.wait(5)

    thread = threading.Thread(target=writer)
    thread.start()
    assert started.wait(2)

    def run_prune():
        result.update(
            prune(
                app.state.artifact_store,
                app.state.sessions,
                older_than_seconds=0,
                apply=True,
            )
        )

    pruner = threading.Thread(target=run_prune)
    pruner.start()
    time.sleep(0.5)
    release.set()
    thread.join(timeout=5)
    pruner.join(timeout=10)
    assert not thread.is_alive() and not pruner.is_alive()
    assert blob.exists()
    assert result["deleted_files"] == 0


def test_prune_refuses_symlinked_artifact_root(app, m3, tmp_path):
    import shutil

    from l10n_platform.artifacts.store import ArtifactStore

    root = app.state.settings.artifact_root
    external = tmp_path / "external-root"
    (external / ".staging").mkdir(parents=True)
    stale = external / ".staging" / ("b" * 32 + ".tmp")
    stale.write_bytes(b"keep")
    shutil.rmtree(root)
    root.symlink_to(external, target_is_directory=True)
    with pytest.raises(DomainError) as error:
        ArtifactStore(root)
    assert error.value.code == "STORAGE_INVALID"
    with pytest.raises(DomainError):
        audit(app.state.artifact_store, app.state.sessions)
    with pytest.raises(DomainError):
        prune(
            app.state.artifact_store,
            app.state.sessions,
            older_than_seconds=0,
            apply=True,
        )
    assert stale.exists()


def test_artifact_store_rejects_dangling_root_link(tmp_path):
    from l10n_platform.artifacts.store import ArtifactStore

    root = tmp_path / "dangling-root"
    root.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    with pytest.raises(DomainError) as error:
        ArtifactStore(root)
    assert error.value.code == "STORAGE_INVALID"
