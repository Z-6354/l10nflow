"""Audit and prune content-addressed artifact storage without touching referenced blobs."""

import os
import re
import time
from contextlib import contextmanager

from sqlalchemy import func, select

from l10n_platform.domain.errors import DomainError
from l10n_platform.release import retention
from l10n_platform.storage.models import Artifact, Release
from l10n_platform.storage.transactions import write_transaction

SHA_NAME = re.compile(r"^[0-9a-f]{64}$")
STAGING_NAME = re.compile(r"^[0-9a-f]{32}\.tmp$")


@contextmanager
def _root_fd(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield None
        return
    except OSError:
        raise DomainError("STORAGE_INVALID", 409, "制品根目录包含不允许的链接") from None
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _subdir_fd(root_descriptor, name):
    if root_descriptor is None:
        yield None
        return
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=root_descriptor,
        )
    except FileNotFoundError:
        yield None
        return
    except OSError:
        raise DomainError("STORAGE_INVALID", 409, "制品目录包含不允许的链接") from None
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _scan_fd(descriptor, pattern):
    rows = []
    if descriptor is None:
        return rows
    try:
        with os.scandir(descriptor) as entries:
            for entry in entries:
                if not pattern.fullmatch(entry.name):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                rows.append((entry.name, stat.st_size, stat.st_mtime))
    except OSError:
        pass
    return rows


def _scan(store):
    with _root_fd(store.root) as root_descriptor:
        with _subdir_fd(root_descriptor, "sha256") as blobs_fd:
            blobs = _scan_fd(blobs_fd, SHA_NAME)
        with _subdir_fd(root_descriptor, ".staging") as staging_fd:
            staging = _scan_fd(staging_fd, STAGING_NAME)
    return blobs, staging


def audit(store, sessions):
    with sessions() as db:
        rows = db.scalar(select(func.count()).select_from(Artifact))
        referenced = set(
            db.scalars(select(Artifact.sha256).where(Artifact.storage_backend != "r2"))
        )
    blobs, staging = _scan(store)
    orphans = [row for row in blobs if row[0] not in referenced]
    return {
        "artifact_rows": rows,
        "unique_referenced_blobs": len(referenced),
        "disk_blobs": len(blobs),
        "disk_bytes": sum(row[1] for row in blobs),
        "orphan_files": len(orphans),
        "orphan_bytes": sum(row[1] for row in orphans),
        "staging_files": len(staging),
        "staging_bytes": sum(row[1] for row in staging),
    }


def _candidates(blobs, staging, referenced, now, older_than_seconds):
    orphans = [
        row for row in blobs if row[0] not in referenced and now - row[2] >= older_than_seconds
    ]
    stale = [row for row in staging if now - row[2] >= older_than_seconds]
    return orphans, stale


def _report(orphans, stale, apply):
    return {
        "dry_run": not apply,
        "orphan_files": len(orphans),
        "orphan_bytes": sum(row[1] for row in orphans),
        "staging_files": len(stale),
        "staging_bytes": sum(row[1] for row in stale),
        "deleted_files": 0,
        "deleted_bytes": 0,
        "failed": 0,
    }


def _retire_releases(db, default, download_lease_seconds):
    if default is None:
        return
    projects = list(
        db.scalars(select(Release.project_id).where(Release.state == "PUBLISHED").distinct())
    )
    for project_id in projects:
        retention.enforce(
            db,
            project_id,
            retention.effective_count(db, project_id, default),
            download_lease_seconds=download_lease_seconds,
        )


def prune(store, sessions, *, older_than_seconds=None, apply=False, retention_count=None):
    """Delete unreferenced blobs and stale staging files older than the threshold.

    The apply path holds the same SQLite write lock as artifact writers while it
    re-reads references and unlinks files, so a blob cannot be committed as
    referenced between the snapshot and deletion.
    """
    now = time.time()
    if older_than_seconds is None:
        older_than_seconds = store.settings.artifact_cleanup_hours * 3600
    if not apply:
        with sessions() as db:
            _retire_releases(db, retention_count, store.settings.download_lease_seconds)
            referenced = set(
                db.scalars(select(Artifact.sha256).where(Artifact.storage_backend != "r2"))
            )
        blobs, staging = _scan(store)
        orphans, stale = _candidates(blobs, staging, referenced, now, older_than_seconds)
        return _report(orphans, stale, False)

    with write_transaction(sessions) as db:
        _retire_releases(db, retention_count, store.settings.download_lease_seconds)
        referenced = set(
            db.scalars(select(Artifact.sha256).where(Artifact.storage_backend != "r2"))
        )
        with (
            _root_fd(store.root) as root_descriptor,
            _subdir_fd(root_descriptor, "sha256") as blobs_fd,
            _subdir_fd(root_descriptor, ".staging") as staging_fd,
        ):
            blobs = _scan_fd(blobs_fd, SHA_NAME)
            staging = _scan_fd(staging_fd, STAGING_NAME)
            orphans, stale = _candidates(blobs, staging, referenced, now, older_than_seconds)
            result = _report(orphans, stale, True)
            for name, size, _ in orphans:
                try:
                    os.unlink(name, dir_fd=blobs_fd)
                    result["deleted_files"] += 1
                    result["deleted_bytes"] += size
                except OSError:
                    result["failed"] += 1
            for name, size, _ in stale:
                try:
                    os.unlink(name, dir_fd=staging_fd)
                    result["deleted_files"] += 1
                    result["deleted_bytes"] += size
                except OSError:
                    result["failed"] += 1
    return result
