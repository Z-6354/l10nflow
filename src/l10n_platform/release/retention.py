"""Keep only the newest N published releases per project.

Retention never removes a release whose artifacts are still referenced by a
channel head, and never removes a release with a build in flight.  Removing an
older release deletes its artifact rows (and their download events) so the
existing content-addressed prune can reclaim the blobs; the release row itself
is kept in ``ARCHIVED`` state as history.
"""

import time

from sqlalchemy import func, select

from l10n_platform.storage.models import (
    Artifact,
    BuildJob,
    ChannelHead,
    Deployment,
    DownloadEvent,
    Release,
)

ACTIVE_BUILD_STATES = ("PENDING", "RUNNING")


def _channel_artifact_ids(db, project_id) -> set[str]:
    referenced: set[str] = set()
    for head in db.scalars(select(ChannelHead).where(ChannelHead.project_id == project_id)):
        signed = (head.manifest_json or {}).get("signed") or {}
        for entry in signed.get("artifacts") or []:
            if isinstance(entry, dict) and entry.get("id"):
                referenced.add(entry["id"])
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


def enforce(db, project_id: str, keep: int, protect: set[str] | None = None) -> list[str]:
    """Archive published releases beyond the newest ``keep`` and drop artifacts.

    ``keep`` of 0 disables retention.  ``protect`` holds release IDs that must
    never be archived (the release currently being published, whose
    ``created_at`` can tie with older rows).  Callers must already hold the
    write transaction so selection, protection checks and deletions are atomic
    with respect to publishing.
    """
    if keep <= 0:
        return []
    protect = protect or set()
    releases = list(
        db.scalars(
            select(Release)
            .where(Release.project_id == project_id, Release.state == "PUBLISHED")
            .order_by(Release.created_at.desc(), Release.id.desc())
        )
    )
    protected = _channel_artifact_ids(db, project_id)
    archived: list[str] = []
    now = int(time.time())
    for release in releases[keep:]:
        if release.id in protect:
            continue
        artifacts = list(db.scalars(select(Artifact).where(Artifact.release_id == release.id)))
        if any(artifact.id in protected for artifact in artifacts):
            continue
        if _active_builds(db, release.id) or _has_deployment(db, release.id):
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
