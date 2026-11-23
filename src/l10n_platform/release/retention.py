"""Keep only the newest N published releases per project.

Retention never removes a release whose artifacts are still referenced by a
current or unexpired channel manifest, a deployment receipt, an in-flight
build, or a download that has started but not finished.  Removing an older
release deletes its artifact rows (and their download events) so the existing
content-addressed prune can reclaim the blobs; the release row itself is kept
in ``ARCHIVED`` state as history.
"""

import time

from sqlalchemy import func, select

from l10n_platform.storage.models import (
    Artifact,
    BuildJob,
    ChannelHead,
    ChannelManifest,
    Deployment,
    DownloadEvent,
    Release,
    Run,
)

ACTIVE_BUILD_STATES = ("PENDING", "RUNNING")
DOWNLOAD_LEASE_SECONDS = 3600


def _manifest_artifact_ids(manifest) -> set[str]:
    signed = (manifest or {}).get("signed") or {}
    return {
        entry["id"]
        for entry in signed.get("artifacts") or []
        if isinstance(entry, dict) and entry.get("id")
    }


def _channel_artifact_ids(db, project_id, now) -> set[str]:
    referenced: set[str] = set()
    for head in db.scalars(select(ChannelHead).where(ChannelHead.project_id == project_id)):
        referenced |= _manifest_artifact_ids(head.manifest_json)
    # Clients may still hold a manifest that has not expired even after a newer
    # one replaced the head, so every unexpired issued manifest protects its
    # artifacts.
    for manifest in db.scalars(
        select(ChannelManifest).where(
            ChannelManifest.project_id == project_id,
            ChannelManifest.expires_at > now,
        )
    ):
        referenced |= _manifest_artifact_ids(manifest.manifest_json)
    return referenced


def _active_builds(db, release_id) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(BuildJob)
            .where(
                BuildJob.release_id == release_id,
                BuildJob.state.in_(ACTIVE_BUILD_STATES),
            )
        )
        or 0
    )


def _has_deployment(db, release_id) -> bool:
    return bool(
        db.scalar(
            select(func.count()).select_from(Deployment).where(Deployment.release_id == release_id)
        )
    )


def _active_downloads(db, artifact_ids, now) -> set[str]:
    if not artifact_ids:
        return set()
    rows = db.scalars(
        select(DownloadEvent.artifact_id).where(
            DownloadEvent.artifact_id.in_(artifact_ids),
            DownloadEvent.outcome == "started",
            DownloadEvent.created_at >= now - DOWNLOAD_LEASE_SECONDS,
        )
    )
    return set(rows)


def enforce(db, project_id: str, keep: int, protect: set[str] | None = None) -> list[str]:
    """Archive published releases beyond the newest ``keep`` and drop artifacts.

    ``keep`` of 0 disables retention.  ``protect`` holds release IDs that must
    never be archived (the release currently being published).  Ordering uses
    ``published_at`` so same-second reservations cannot reorder the result.
    Callers must already hold the write transaction so selection, protection
    checks and deletions are atomic with respect to publishing, deployment and
    download start.
    """
    if keep <= 0:
        return []
    protect = protect or set()
    now = int(time.time())
    releases = list(
        db.scalars(
            select(Release)
            .where(Release.project_id == project_id, Release.state == "PUBLISHED")
            .order_by(
                func.coalesce(Release.published_at, Release.created_at).desc(),
                Release.created_at.desc(),
                Release.id.desc(),
            )
        )
    )
    protected = _channel_artifact_ids(db, project_id, now)
    archived: list[str] = []
    grouped = {}
    for release in releases:
        grouped.setdefault(release.platform, []).append(release)
    candidates = [release for rows in grouped.values() for release in rows[keep:]]
    for release in candidates:
        if release.id in protect:
            continue
        web_run_id = (release.release_lock or {}).get("web_deploy_run_id")
        if web_run_id:
            web_run = db.get(Run, web_run_id)
            if web_run is not None and web_run.state not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                continue
        artifacts = list(db.scalars(select(Artifact).where(Artifact.release_id == release.id)))
        if any(artifact.id in protected for artifact in artifacts):
            continue
        if _active_builds(db, release.id) or _has_deployment(db, release.id):
            continue
        if _active_downloads(db, {artifact.id for artifact in artifacts}, now):
            continue
        for artifact in artifacts:
            db.query(DownloadEvent).filter(DownloadEvent.artifact_id == artifact.id).delete(
                synchronize_session=False
            )
            db.delete(artifact)
        release.state = "ARCHIVED"
        lock = dict(release.release_lock or {})
        lock["retention"] = {
            "archived_at": now,
            "deleted_artifacts": len(artifacts),
            "keep": keep,
        }
        release.release_lock = lock
        archived.append(release.version)
    db.flush()
    return archived
