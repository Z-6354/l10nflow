from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.release import (
    ArtifactPromoteInput,
    ArtifactView,
    ChannelPublishInput,
    ChannelView,
    ReleasePublishInput,
    ReleaseView,
)
from l10n_platform.domain.views import Envelope
from l10n_platform.release import versioning
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import Artifact, ChannelHead, Project, Release, RepositoryBinding

router = APIRouter(prefix="/api/admin/v1", tags=["releases"])


def release_data(row):
    return {
        "id": row.id,
        "version": row.version,
        "state": row.state,
        "source_sha": row.source_sha,
        "created_at": row.created_at,
    }


def artifact_data(row):
    return {
        "id": row.id,
        "project_id": row.project_id,
        "release_id": row.release_id,
        "kind": row.kind,
        "stage": row.stage,
        "visibility": row.visibility,
        "sha256": row.sha256,
        "size": row.size,
        "created_at": row.created_at,
    }


def channel_data(row):
    signed = (row.manifest_json or {}).get("signed") or {}
    release = signed.get("release") or {}
    return {
        "platform": row.platform,
        "arch": row.arch,
        "channel": row.channel,
        "sequence": row.sequence,
        "version": release.get("version"),
        "updated_at": row.updated_at,
    }


@router.get("/projects/{project_id}/releases", response_model=Envelope[list[ReleaseView]])
def list_releases(project_id: str, request: Request, db: DB, actor: Actor):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    return result(
        request,
        [
            release_data(row)
            for row in db.scalars(
                select(Release)
                .where(Release.project_id == project_id)
                .order_by(Release.created_at.desc())
            )
        ],
    )


@router.post(
    "/projects/{project_id}/releases", status_code=201, response_model=Envelope[ReleaseView]
)
def reserve_release(project_id: str, request: Request, db: DB, actor: Actor):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    row = versioning.reserve(db, project_id)
    audit(db, actor.id, "RELEASE_VERSION_RESERVED", row.id, project_id, {"version": row.version})
    return result(request, release_data(row))


@router.post(
    "/projects/{project_id}/releases/{version}/publish",
    response_model=Envelope[ReleaseView],
)
def publish_release(
    project_id: str,
    version: str,
    body: ReleasePublishInput,
    request: Request,
    db: DB,
    actor: Actor,
):
    release = versioning.require(db, project_id, version)
    if release.state == "PUBLISHED":
        return result(request, release_data(release))
    if release.state != "RESERVED":
        raise DomainError("PRECONDITION_FAILED", 409, "发行版本不可发布")
    artifacts = []
    for identity in body.artifact_ids:
        artifact = db.get(Artifact, identity)
        if artifact is None or artifact.project_id != project_id:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品不存在或不属于此项目")
        if artifact.release_id != release.id or artifact.stage != "final":
            raise DomainError("ARTIFACT_MISMATCH", 409, "只有本次发行的最终制品可以发布")
        artifacts.append(artifact)
    source_sha = body.source_sha or release.source_sha
    if source_sha is None:
        raise DomainError("CONFIG_INVALID", 422, "发布必须提供来源提交")
    binding = db.scalar(
        select(RepositoryBinding).where(
            RepositoryBinding.project_id == project_id,
            RepositoryBinding.role == "source",
        )
    )
    release_lock = dict(release.release_lock or {})
    if binding and binding.source_digest:
        release_lock["source_digest"] = binding.source_digest
    release_lock["artifacts"] = sorted(artifact.sha256 for artifact in artifacts)
    release.state = "PUBLISHED"
    release.source_sha = source_sha
    release.source_tag = body.source_tag or release.source_tag
    release.release_lock = release_lock
    audit(
        db,
        actor.id,
        "RELEASE_PUBLISHED",
        release.id,
        project_id,
        {"version": release.version, "source_sha": source_sha},
    )
    db.flush()
    return result(request, release_data(release))


@router.get("/projects/{project_id}/artifacts", response_model=Envelope[list[ArtifactView]])
def list_artifacts(
    project_id: str,
    request: Request,
    db: DB,
    actor: Actor,
    release_version: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=100, ge=1, le=500),
):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    query = select(Artifact).where(Artifact.project_id == project_id)
    if release_version:
        release = versioning.require(db, project_id, release_version)
        query = query.where(Artifact.release_id == release.id)
    rows = db.scalars(query.order_by(Artifact.created_at.desc()).limit(limit))
    return result(request, [artifact_data(row) for row in rows])


@router.post(
    "/projects/{project_id}/artifacts/{artifact_id}/promote",
    response_model=Envelope[ArtifactView],
)
def promote_artifact(
    project_id: str,
    artifact_id: str,
    body: ArtifactPromoteInput,
    request: Request,
    db: DB,
    actor: Actor,
):
    artifact = db.get(Artifact, artifact_id)
    if artifact is None or artifact.project_id != project_id:
        raise DomainError("NOT_FOUND", 404, "制品不存在")
    if artifact.stage == "final" and artifact.visibility == body.visibility:
        return result(request, artifact_data(artifact))
    data = request.app.state.artifact_store.read(artifact)
    promoted = request.app.state.artifact_store.put(
        db,
        project_id,
        data,
        artifact.kind,
        visibility=body.visibility,
        release_id=artifact.release_id,
        stage="final",
    )
    audit(
        db,
        actor.id,
        "ARTIFACT_PROMOTED",
        promoted.id,
        project_id,
        {
            "source_artifact": artifact.id,
            "kind": artifact.kind,
            "visibility": body.visibility,
        },
    )
    return result(request, artifact_data(promoted))


@router.get("/projects/{project_id}/channels", response_model=Envelope[list[ChannelView]])
def list_channels(project_id: str, request: Request, db: DB, actor: Actor):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    rows = db.scalars(
        select(ChannelHead)
        .where(ChannelHead.project_id == project_id)
        .order_by(ChannelHead.updated_at.desc())
    )
    return result(request, [channel_data(row) for row in rows])


@router.get("/projects/{project_id}/channels/{platform}/{arch}/{channel}")
def get_channel(
    project_id: str, platform: str, arch: str, channel: str, request: Request, db: DB, actor: Actor
):
    manifest = request.app.state.releases.get_channel(db, project_id, platform, arch, channel)
    if manifest is None:
        raise DomainError("NOT_FOUND", 404, "渠道不存在")
    return result(request, manifest)


@router.post("/projects/{project_id}/channels/{platform}/{arch}/{channel}")
def publish_channel(
    project_id: str,
    platform: str,
    arch: str,
    channel: str,
    body: ChannelPublishInput,
    request: Request,
    db: DB,
    actor: Actor,
):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    artifacts = []
    for identity in body.artifact_ids:
        artifact = db.get(Artifact, identity)
        if artifact is None or artifact.project_id != project_id:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品不存在或不属于此项目")
        artifacts.append(artifact)
    envelope = request.app.state.releases.publish_channel(
        db,
        project_id,
        platform,
        arch,
        channel,
        body.release_version,
        artifacts,
        body.compatibility,
        body.expected_sequence,
    )
    audit(
        db,
        actor.id,
        "CHANNEL_PUBLISHED",
        f"{platform}/{arch}/{channel}",
        project_id,
        {"sequence": envelope["signed"]["sequence"], "version": body.release_version},
    )
    return result(request, envelope)
