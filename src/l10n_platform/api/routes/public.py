from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy import func, or_, select

from l10n_platform.api.dependencies import DB
from l10n_platform.api.pagination import (
    PublicHistoryPageLimit,
    PublicPageLimit,
    apply_release_cursor,
    release_page,
)
from l10n_platform.api.responses import result
from l10n_platform.domain.errors import DomainError
from l10n_platform.release.versioning import upstream_sha
from l10n_platform.release.windows_download import download_record
from l10n_platform.storage.models import (
    Artifact,
    ChannelHead,
    Project,
    Release,
    RepositoryBinding,
    Run,
)
from l10n_platform.storage.transactions import write_transaction

router = APIRouter(prefix="/api/public/v1", tags=["public"])


def public_project(db, slug):
    project = db.scalar(select(Project).where(Project.slug == slug))
    if not project or project.page_visibility != "public" or not project.enabled:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    return project


def _published_source_sha(db, release, download):
    # Historical Android releases stored the candidate in source_sha. Recover the
    # upstream SHA from the matching publication receipt without rewriting signed feeds.
    if (
        (release.release_lock or {}).get("delivery_intent") != "android_website"
        or not download.get("artifact_id")
        or not release.source_sha
        or release.source_sha != download.get("candidate_sha")
    ):
        return release.source_sha
    receipt = Run.spec["android_publish"]
    runs = db.scalars(
        select(Run).where(
            Run.project_id == release.project_id,
            receipt["artifact_id"].as_string() == download["artifact_id"],
            receipt["version"].as_string() == release.version,
        )
    )
    sources = {upstream_sha(run) for run in runs if run.spec.get("source_head")}
    return sources.pop() if len(sources) == 1 else release.source_sha


def release_data(db, release, project):
    query = select(Artifact).where(
        Artifact.project_id == project.id,
        Artifact.release_id == release.id,
        Artifact.visibility == "public",
    )
    locked = set((release.release_lock or {}).get("artifact_ids") or [])
    if locked:
        # The published set is authoritative; generated feeds are derived later.
        query = query.where(or_(Artifact.id.in_(locked), Artifact.kind == "update_feed"))
    artifacts = list(db.scalars(query))
    download = download_record(release) or {}

    def filename(artifact):
        if artifact.id == download.get("artifact_id"):
            return download["name"]
        return f"{artifact.kind}-{artifact.sha256[:12]}"

    return {
        "version": release.version,
        "platform": release.platform,
        "source_sha": _published_source_sha(db, release, download),
        "published_at": release.published_at or release.created_at,
        "files": [
            {
                "id": artifact.id,
                "kind": artifact.kind,
                "size": artifact.size,
                "sha256": artifact.sha256,
                "url": f"/downloads/{artifact.id}/{filename(artifact)}",
            }
            for artifact in artifacts
        ],
    }


@router.get("/projects/{slug}")
def project(
    slug: str,
    request: Request,
    db: DB,
    limit: PublicPageLimit,
    cursor: str | None = Query(default=None, max_length=64),
):
    row = public_project(db, slug)
    binding = db.scalar(
        select(RepositoryBinding).where(
            RepositoryBinding.project_id == row.id, RepositoryBinding.role == "source"
        )
    )
    order_at = func.coalesce(Release.published_at, Release.created_at)
    query = apply_release_cursor(
        select(Release).where(
            Release.project_id == row.id,
            Release.state == "PUBLISHED",
        ),
        Release,
        cursor,
        order_column=order_at,
    )
    rows = list(db.scalars(query.order_by(order_at.desc(), Release.id.desc()).limit(limit + 1)))
    releases, next_cursor = release_page(
        rows,
        limit,
        stamp_fn=lambda item: item.published_at
        if item.published_at is not None
        else item.created_at,
    )
    if cursor is None:
        present = {release.platform for release in releases}
        for platform_name in row.platforms:
            if platform_name in present:
                continue
            latest_for_platform = db.scalar(
                select(Release)
                .where(
                    Release.project_id == row.id,
                    Release.state == "PUBLISHED",
                    Release.platform == platform_name,
                )
                .order_by(order_at.desc(), Release.id.desc())
                .limit(1)
            )
            if latest_for_platform is not None:
                releases.append(latest_for_platform)
                present.add(platform_name)
        releases.sort(
            key=lambda item: (
                item.published_at if item.published_at is not None else item.created_at,
                item.id,
            ),
            reverse=True,
        )
    return result(
        request,
        {
            "name": row.name,
            "slug": row.slug,
            "upstream_url": row.upstream_url,
            "platforms": row.platforms,
            "localization_repo_url": binding.url if binding else None,
            "current_releases": [release_data(db, release, row) for release in releases],
        },
        next_cursor=next_cursor,
    )


@router.get("/projects/{slug}/releases")
def releases(
    slug: str,
    request: Request,
    db: DB,
    limit: PublicHistoryPageLimit,
    cursor: str | None = Query(default=None, max_length=64),
):
    row = public_project(db, slug)
    order_at = func.coalesce(Release.published_at, Release.created_at)
    query = apply_release_cursor(
        select(Release).where(
            Release.project_id == row.id,
            Release.state == "PUBLISHED",
        ),
        Release,
        cursor,
        order_column=order_at,
    )
    rows = list(db.scalars(query.order_by(order_at.desc(), Release.id.desc()).limit(limit + 1)))
    page, next_cursor = release_page(
        rows,
        limit,
        stamp_fn=lambda item: item.published_at
        if item.published_at is not None
        else item.created_at,
    )
    return result(
        request,
        [release_data(db, release, row) for release in page],
        next_cursor=next_cursor,
    )


class LatestRelease(BaseModel):
    tag_name: str
    name: str
    draft: Literal[False] = False
    prerelease: Literal[False] = False


@router.get("/projects/{slug}/releases/latest", response_model=LatestRelease)
def latest_release(
    slug: str,
    db: DB,
    platform: Literal["windows", "linux", "android", "web", "legacy"] | None = None,
):
    row = public_project(db, slug)
    query = select(Release.version).where(
        Release.project_id == row.id, Release.state == "PUBLISHED"
    )
    if platform is not None:
        query = query.where(Release.platform == platform)
    version = db.scalar(
        query.order_by(
            func.coalesce(Release.published_at, Release.created_at).desc(), Release.id.desc()
        ).limit(1)
    )
    if version is None:
        raise DomainError("NOT_FOUND", 404, "版本不存在")
    return LatestRelease(tag_name=f"v{version}", name=version)


@router.get("/projects/{slug}/releases/{version}")
def release(slug: str, version: str, request: Request, db: DB, platform: str | None = None):
    row = public_project(db, slug)
    query = select(Release).where(
        Release.project_id == row.id,
        Release.version == version,
        Release.state == "PUBLISHED",
    )
    if platform is not None:
        query = query.where(Release.platform == platform)
    values = list(db.scalars(query))
    if len(values) > 1:
        raise DomainError("CONFIG_INVALID", 409, "同版本存在多个平台，请指定 platform")
    value = values[0] if values else None
    if value is None:
        raise DomainError("NOT_FOUND", 404, "版本不存在")
    return {"data": release_data(db, value, row), "meta": {"request_id": request.state.request_id}}


@router.get(
    "/projects/{slug}/updates/{platform}/{filename}",
    response_class=Response,
    responses={
        200: {"content": {"application/yaml": {}, "application/json": {}}},
        307: {"description": "Redirect to the published installer"},
        404: {"description": "Update file unavailable"},
    },
)
@router.head("/projects/{slug}/updates/{platform}/{filename}", include_in_schema=False)
def update_file(slug: str, platform: str, filename: str, request: Request, db: DB):
    project = public_project(db, slug)
    artifact = request.app.state.releases.generic_update(db, project.id, platform, filename)
    headers = {"Cache-Control": "no-store"}
    if artifact.kind == "installer":
        return RedirectResponse(f"/downloads/{artifact.id}/{filename}", headers=headers)
    media_type = "application/json" if filename.endswith(".json") else "application/yaml"
    with request.app.state.artifact_store.open_verified(artifact) as blob:
        return Response(blob.read(), media_type=media_type, headers=headers)


@router.get("/projects/{slug}/channels/{platform}/{arch}/{channel}.json")
def channel(
    slug: str, platform: str, arch: str, channel: str, request: Request, response: Response, db: DB
):
    row = public_project(db, slug)
    releases = request.app.state.releases
    manifest = releases.get_channel(db, row.id, platform, arch, channel)
    if platform == "android" and manifest is not None:
        response.headers["Cache-Control"] = "no-store"
        if releases.channel_expired(manifest):
            # End the read snapshot before taking the write lock. Recheck the project and head.
            db.commit()
            with write_transaction(request.app.state.sessions) as writer:
                project = public_project(writer, slug)
                head = writer.get(ChannelHead, (project.id, platform, arch, channel))
                manifest = releases.refresh_android_channel(writer, head)
    if manifest is None:
        raise DomainError("NOT_FOUND", 404, "渠道不存在")
    return manifest
