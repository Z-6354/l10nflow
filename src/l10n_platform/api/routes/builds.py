from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.pagination import ApiPageLimit, apply_release_cursor, release_page
from l10n_platform.api.responses import result
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.release import BuildInput, BuildView
from l10n_platform.domain.views import Envelope
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import BuildJob

router = APIRouter(prefix="/api/admin/v1", tags=["builds"])


def build_data(row):
    return {
        "id": row.id,
        "project_id": row.project_id,
        "release_id": row.release_id,
        "platform": row.platform,
        "arch": row.arch,
        "state": row.state,
        "attempts": row.attempts,
        "result": row.result_json,
    }


@router.post("/projects/{project_id}/builds", status_code=201, response_model=Envelope[BuildView])
def create_build(project_id: str, body: BuildInput, request: Request, db: DB, actor: Actor):
    job = request.app.state.build_service.create(
        db,
        project_id,
        body.release_version,
        body.platform,
        body.arch,
        body.candidate_sha,
        body.toolchain_digest,
        body.kind,
        release_id=body.release_id,
    )
    audit(
        db,
        actor.id,
        "BUILD_CREATED",
        job.id,
        project_id,
        {"platform": body.platform, "arch": body.arch},
    )
    return result(request, build_data(job))


@router.get("/projects/{project_id}/builds", response_model=Envelope[list[BuildView]])
def list_builds(
    project_id: str,
    request: Request,
    db: DB,
    actor: Actor,
    limit: ApiPageLimit,
    cursor: str | None = Query(default=None, max_length=64),
):
    query = apply_release_cursor(
        select(BuildJob).where(BuildJob.project_id == project_id), BuildJob, cursor
    )
    rows = list(
        db.scalars(query.order_by(BuildJob.created_at.desc(), BuildJob.id.desc()).limit(limit + 1))
    )
    page, next_cursor = release_page(rows, limit)
    return result(request, [build_data(row) for row in page], next_cursor=next_cursor)


@router.get("/builds/{build_id}", response_model=Envelope[BuildView])
def get_build(build_id: str, request: Request, db: DB, actor: Actor):
    job = db.get(BuildJob, build_id)
    if job is None:
        raise DomainError("NOT_FOUND", 404, "构建任务不存在")
    return result(request, build_data(job))


@router.post("/builds/{build_id}/run")
def run_build(build_id: str, request: Request, db: DB, actor: Actor):
    # Release the request write transaction; the runner owns its own short transactions.
    db.commit()
    outcome = request.app.state.build_service.run(build_id)
    with request.app.state.sessions.begin() as audit_db:
        audit(
            audit_db, actor.id, "BUILD_RUN_COMPLETED", build_id, None, {"state": outcome["state"]}
        )
    return result(request, outcome)
