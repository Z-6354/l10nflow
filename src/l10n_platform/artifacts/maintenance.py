"""Audit and prune content-addressed artifact storage without touching referenced blobs."""

import os
import re
import time

from sqlalchemy import func, select

from l10n_platform.storage.models import Artifact

SHA_NAME = re.compile(r"^[0-9a-f]{64}$")


def _scan(store):
    blobs, staging = [], []
    base = store.root / "sha256"
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                try:
                    if not entry.is_file(follow_symlinks=False) or not SHA_NAME.fullmatch(
                        entry.name
                    ):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                    blobs.append((entry.path, entry.name, stat.st_size, stat.st_mtime))
                except OSError:
                    continue
    except OSError:
        pass
    staging_root = store.root / ".staging"
    try:
        with os.scandir(staging_root) as entries:
            for entry in entries:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                    staging.append((entry.path, stat.st_size, stat.st_mtime))
                except OSError:
                    continue
    except OSError:
        pass
    return blobs, staging


def audit(store, sessions):
    with sessions() as db:
        rows = db.scalar(select(func.count()).select_from(Artifact))
        referenced = set(db.scalars(select(Artifact.sha256)))
    blobs, staging = _scan(store)
    orphans = [row for row in blobs if row[1] not in referenced]
    return {
        "artifact_rows": rows,
        "unique_referenced_blobs": len(referenced),
        "disk_blobs": len(blobs),
        "disk_bytes": sum(row[2] for row in blobs),
        "orphan_files": len(orphans),
        "orphan_bytes": sum(row[2] for row in orphans),
        "staging_files": len(staging),
        "staging_bytes": sum(row[1] for row in staging),
    }


def prune(store, sessions, *, older_than_seconds=86400, apply=False):
    """Delete unreferenced blobs and stale staging files older than the threshold."""
    now = time.time()
    with sessions() as db:
        referenced = set(db.scalars(select(Artifact.sha256)))
    blobs, staging = _scan(store)
    candidates = [
        row for row in blobs if row[1] not in referenced and now - row[3] >= older_than_seconds
    ]
    stale_staging = [row for row in staging if now - row[2] >= older_than_seconds]
    result = {
        "dry_run": not apply,
        "orphan_files": len(candidates),
        "orphan_bytes": sum(row[2] for row in candidates),
        "staging_files": len(stale_staging),
        "staging_bytes": sum(row[1] for row in stale_staging),
        "deleted_files": 0,
        "deleted_bytes": 0,
        "failed": 0,
    }
    if not apply:
        return result
    for path, _, size, _ in candidates:
        try:
            os.unlink(path)
            result["deleted_files"] += 1
            result["deleted_bytes"] += size
        except OSError:
            result["failed"] += 1
    for path, size, _ in stale_staging:
        try:
            os.unlink(path)
            result["deleted_files"] += 1
            result["deleted_bytes"] += size
        except OSError:
            result["failed"] += 1
    return result
