from fastapi import APIRouter, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.release import ChannelPublishInput, ReleaseView
from l10n_platform.domain.views import Envelope
from l10n_platform.release import versioning
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import Artifact, Project, Release

router = APIRouter(prefix="/api/admin/v1", tags=["releases"])


def release_data(row):
    return {
        "id": row.id,
        "version": row.version,
        "state": row.state,
        "source_sha": row.source_sha,
        "created_at": row.created_at,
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
