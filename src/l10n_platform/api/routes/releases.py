import time

from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.pagination import ApiPageLimit, apply_release_cursor, release_page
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
from l10n_platform.release import retention, versioning, windows_download
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import (
    Artifact,
    BuildJob,
    ChannelHead,
    Project,
    Release,
    RepositoryBinding,
    Run,
)

router = APIRouter(prefix="/api/admin/v1", tags=["releases"])


def release_data(row):
    return {
        "id": row.id,
        "version": row.version,
        "platform": row.platform,
        "state": row.state,
        "source_sha": row.source_sha,
        "created_at": row.created_at,
        "website_download_only": windows_download.website_only(row),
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
        "candidate_sha": row.candidate_sha,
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
def list_releases(
    project_id: str,
    request: Request,
    db: DB,
    actor: Actor,
    limit: ApiPageLimit,
    cursor: str | None = Query(default=None, max_length=64),
):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    query = apply_release_cursor(
        select(Release).where(Release.project_id == project_id), Release, cursor
    )
    rows = list(
        db.scalars(query.order_by(Release.created_at.desc(), Release.id.desc()).limit(limit + 1))
    )
    page, next_cursor = release_page(rows, limit)
    return result(request, [release_data(row) for row in page], next_cursor=next_cursor)


@router.post(
    "/projects/{project_id}/releases", status_code=201, response_model=Envelope[ReleaseView]
)
def reserve_release(
    project_id: str, request: Request, db: DB, actor: Actor, platform: str = "legacy"
):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    row = versioning.reserve(db, project_id, platform)
    audit(
        db,
        actor.id,
        "RELEASE_VERSION_RESERVED",
        row.id,
        project_id,
        {"version": row.version, "platform": row.platform},
    )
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
    release = versioning.require(db, project_id, version, body.platform)
    intent = (release.release_lock or {}).get("delivery_intent")
    if windows_download.website_only(release) and intent != "android_website":
        if body.source_sha not in (None, release.source_sha):
            raise DomainError("SOURCE_CONFLICT", 409, "网页下载发行的上游来源已锁定")
        was_published = release.state == "PUBLISHED"
        windows_download.publish(
            db,
            release,
            body.artifact_ids,
            actor=actor.id,
            retention_count=request.app.state.settings.release_retention_count,
            download_lease_seconds=request.app.state.settings.download_lease_seconds,
        )
        if intent in {"web_website", "linux_website"} and not was_published:
            platform = "web" if intent == "web_website" else "linux"
            artifact_id = body.artifact_ids[0]
            outcome = request.app.state.platform_releases.publish_website_channel(
                db, project_id, release.version, platform, artifact_id
            )
            publish_key = f"{platform}_publish"
            for run in db.scalars(select(Run).where(Run.project_id == project_id)):
                built = (run.spec or {}).get(f"{platform}_build") or {}
                if built.get("version") != release.version:
                    continue
                if job_id := built.get("job_id"):
                    job = db.get(BuildJob, job_id)
                    result_json = (job.result_json or {}) if job is not None else {}
                    artifact_ids = {
                        item.get("artifact_id")
                        for item in (result_json.get("artifacts") or ())
                        if isinstance(item, dict)
                    }
                    if result_json.get("artifact_id"):
                        artifact_ids.add(result_json["artifact_id"])
                    if (
                        job is None
                        or job.state != "VERIFIED"
                        or job.release_id != release.id
                        or artifact_id not in artifact_ids
                    ):
                        continue
                elif run.state in {"FAILED", "CANCELLED"}:
                    continue
                run.spec = {
                    **run.spec,
                    publish_key: {
                        "version": release.version,
                        "artifact_id": artifact_id,
                        "manifest": outcome["manifest"],
                        "state": "PUBLISHED",
                    },
                }
            audit(
                db,
                actor.id,
                "CHANNEL_PUBLISHED",
                f"{platform}/{outcome['arch']}/{outcome['channel']}",
                project_id,
                {
                    "sequence": outcome["manifest"]["signed"]["sequence"],
                    "version": release.version,
                },
            )
        return result(request, release_data(release))
    if (release.release_lock or {}).get("delivery_intent") == "android_website":
        lock = release.release_lock or {}
        record = lock.get("hosted_download") or {}
        expected_artifacts = [record.get("artifact_id")]
        receipt = None
        matched_run = None
        for run in db.scalars(select(Run).where(Run.project_id == project_id)):
            checkpoint = (run.spec or {}).get("android_publish") or {}
            if checkpoint.get("version") == release.version and checkpoint.get(
                "artifact_id"
            ) == record.get("artifact_id"):
                receipt = checkpoint.get("manifest")
                matched_run = run
                break
        if release.state == "PUBLISHED":
            accepted_shas = {release.source_sha}
            if migrated := lock.get("migrated_from_source_sha"):
                accepted_shas.add(migrated)
            if (
                (body.source_sha is not None and body.source_sha not in accepted_shas)
                or body.artifact_ids != expected_artifacts
                or not isinstance(receipt, dict)
            ):
                raise DomainError("SOURCE_CONFLICT", 409, "Android 发布重放输入与不可变回执不一致")
            return result(request, release_data(release))
        expected_upstream = (
            versioning.upstream_sha(matched_run) if matched_run is not None else release.source_sha
        )
        if body.source_sha not in (None, release.source_sha, expected_upstream):
            raise DomainError("SOURCE_CONFLICT", 409, "Android 发行来源未锁定")
        project = db.get(Project, project_id)
        if project is None or not project.enabled or project.page_visibility != "public":
            raise DomainError("CONFIG_BLOCKED", 409, "需要先启用并公开客户项目页")
        artifact = db.get(Artifact, body.artifact_ids[0]) if len(body.artifact_ids) == 1 else None
        if (
            artifact is None
            or artifact.id != record.get("artifact_id")
            or artifact.release_id != release.id
            or artifact.stage != "final"
            or artifact.project_id != release.project_id
            or artifact.kind != record.get("kind")
            or artifact.sha256 != record.get("sha256")
            or not record.get("candidate_sha")
            or artifact.candidate_sha != record["candidate_sha"]
        ):
            raise DomainError("ARTIFACT_MISMATCH", 409, "Android 制品与发行锁不一致")
        artifact.visibility = "public"
        if expected_upstream and expected_upstream != release.source_sha:
            release.release_lock = {
                **lock,
                "migrated_from_source_sha": release.source_sha,
            }
            release.source_sha = expected_upstream
        elif expected_upstream:
            release.source_sha = expected_upstream
        release.state, release.published_at = "PUBLISHED", int(time.time())
        from l10n_platform.policies import resolve_channel_arch

        arch = resolve_channel_arch(request.app.state.settings, "android")
        head = db.get(ChannelHead, (project_id, "android", arch, "stable"))
        outcome = request.app.state.platform_releases.publish_in_transaction(
            db,
            project_id,
            release.version,
            "android",
            arch,
            "stable",
            artifact.id,
            {},
            head.sequence if head else 0,
        )
        for run in db.scalars(select(Run).where(Run.project_id == project_id)):
            checkpoint = (run.spec or {}).get("android_publish") or {}
            if (
                checkpoint.get("version") == release.version
                and checkpoint.get("artifact_id") == artifact.id
            ):
                run.spec = {
                    **run.spec,
                    "android_publish": {
                        **checkpoint,
                        "manifest": outcome["manifest"],
                        "state": "PUBLISHED",
                    },
                }
        audit(
            db,
            actor.id,
            "ANDROID_RELEASE_PUBLISHED",
            release.id,
            project_id,
            {"version": release.version, "sequence": outcome["manifest"]["signed"]["sequence"]},
        )
        return result(request, release_data(release))
    binding = db.scalar(
        select(RepositoryBinding).where(
            RepositoryBinding.project_id == project_id,
            RepositoryBinding.role == "source",
        )
    )
    if binding is None:
        raise DomainError("CAPABILITY_MISSING", 409, "缺少可信来源，不能发布版本")
    verified = {value for value in (binding.verified_refs or {}).values()}
    built = {
        row.candidate_sha
        for row in db.scalars(
            select(BuildJob).where(
                BuildJob.project_id == project_id,
                BuildJob.release_id == release.id,
                BuildJob.state == "VERIFIED",
            )
        )
        if row.candidate_sha
    }
    trusted = binding.head_sha if binding.head_sha in verified else None
    if body.source_sha is not None:
        if body.source_sha not in verified and body.source_sha not in built:
            raise DomainError("SOURCE_CONFLICT", 409, "来源提交不属于已核验来源或已验收构建")
        if trusted is not None and body.source_sha != trusted:
            raise DomainError("SOURCE_CONFLICT", 409, "来源提交与已锁定的默认分支不一致")
        trusted = body.source_sha
    if trusted is None:
        raise DomainError("CONFIG_INVALID", 422, "发布必须提供来源提交")
    source_sha = trusted
    if release.state == "PUBLISHED":
        locked = set((release.release_lock or {}).get("artifact_ids") or [])
        if set(body.artifact_ids) != locked or (
            release.source_sha and release.source_sha != source_sha
        ):
            raise DomainError("PRECONDITION_FAILED", 409, "已发布版本不可更换来源或制品")
        retention.enforce(
            db,
            project_id,
            retention.effective_count(
                db, project_id, request.app.state.settings.release_retention_count
            ),
            protect={release.id},
            download_lease_seconds=request.app.state.settings.download_lease_seconds,
        )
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
        if artifact.candidate_sha and artifact.candidate_sha != source_sha:
            raise DomainError("SOURCE_CONFLICT", 409, "构建候选提交与发行来源不一致")
        artifacts.append(artifact)
    if not any(artifact.candidate_sha == source_sha for artifact in artifacts):
        raise DomainError("ARTIFACT_MISMATCH", 409, "缺少与来源提交一致的构建制品")
    release_lock = dict(release.release_lock or {})
    if binding.source_digest and binding.head_sha == source_sha:
        release_lock["source_digest"] = binding.source_digest
    release_lock["artifact_ids"] = sorted(artifact.id for artifact in artifacts)
    release_lock["artifacts"] = sorted(artifact.sha256 for artifact in artifacts)
    release.state = "PUBLISHED"
    release.published_at = int(time.time())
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
    archived = retention.enforce(
        db,
        project_id,
        retention.effective_count(
            db, project_id, request.app.state.settings.release_retention_count
        ),
        protect={release.id},
        download_lease_seconds=request.app.state.settings.download_lease_seconds,
    )
    if archived:
        audit(
            db,
            actor.id,
            "RELEASE_RETENTION_ARCHIVED",
            release.id,
            project_id,
            {"versions": archived},
        )
    return result(request, release_data(release))


@router.get("/projects/{project_id}/artifacts", response_model=Envelope[list[ArtifactView]])
def list_artifacts(
    project_id: str,
    request: Request,
    db: DB,
    actor: Actor,
    limit: ApiPageLimit,
    release_version: str | None = Query(default=None, max_length=32),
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
    if artifact.release_id:
        release = db.get(Release, artifact.release_id)
        if release is not None and windows_download.website_only(release):
            raise DomainError("PRECONDITION_FAILED", 409, "网页安装包只能由本轮验收和发行提升")
    if artifact.stage == "final" and artifact.visibility == body.visibility:
        return result(request, artifact_data(artifact))
    if artifact.stage == "final" and artifact.visibility == "public":
        raise DomainError("PRECONDITION_FAILED", 409, "已公开的最终制品不可更改可见性")
    existing = db.scalar(
        select(Artifact).where(
            Artifact.project_id == project_id,
            Artifact.sha256 == artifact.sha256,
            Artifact.kind == artifact.kind,
            Artifact.stage == "final",
            Artifact.visibility == body.visibility,
            Artifact.candidate_sha.is_(None)
            if artifact.candidate_sha is None
            else Artifact.candidate_sha == artifact.candidate_sha,
            Artifact.release_id.is_(None)
            if artifact.release_id is None
            else Artifact.release_id == artifact.release_id,
        )
    )
    if existing is not None:
        return result(request, artifact_data(existing))
    with request.app.state.artifact_store.open_verified(artifact):
        promoted = request.app.state.artifact_store.record(
            db,
            project_id,
            artifact.sha256,
            artifact.size,
            artifact.kind,
            visibility=body.visibility,
            release_id=artifact.release_id,
            stage="final",
            candidate_sha=artifact.candidate_sha,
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
        release_id=body.release_id,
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
