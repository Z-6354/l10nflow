from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.pagination import ApiPageLimit, apply_release_cursor, release_page
from l10n_platform.api.responses import result
from l10n_platform.domain.release import DeploymentInput, DeploymentView
from l10n_platform.domain.views import Envelope
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import Deployment

router = APIRouter(prefix="/api/admin/v1", tags=["deployments"])


def deployment_data(row):
    return {
        "id": row.id,
        "project_id": row.project_id,
        "release_id": row.release_id,
        "artifact_id": row.artifact_id,
        "state": row.state,
        "previous_ref": row.previous_ref,
        "current_ref": row.current_ref,
        "receipt_digest": row.receipt_digest,
        "created_at": row.created_at,
    }


@router.post(
    "/projects/{project_id}/deployments", status_code=201, response_model=Envelope[DeploymentView]
)
def deploy(project_id: str, body: DeploymentInput, request: Request, db: DB, actor: Actor):
    db.commit()
    row = request.app.state.deploy_service.deploy(
        project_id, body.release_version, body.artifact_id, body.entry
    )
    with request.app.state.sessions.begin() as audit_db:
        audit(
            audit_db,
            actor.id,
            "WEB_DEPLOYED",
            row.id,
            project_id,
            {"state": row.state, "current": row.current_ref},
        )
    return result(request, deployment_data(row))


@router.get("/projects/{project_id}/deployments", response_model=Envelope[list[DeploymentView]])
def list_deployments(
    project_id: str,
    request: Request,
    db: DB,
    actor: Actor,
    limit: ApiPageLimit,
    cursor: str | None = Query(default=None, max_length=64),
):
    query = apply_release_cursor(
        select(Deployment).where(Deployment.project_id == project_id), Deployment, cursor
    )
    rows = list(
        db.scalars(
            query.order_by(Deployment.created_at.desc(), Deployment.id.desc()).limit(limit + 1)
        )
    )
    page, next_cursor = release_page(rows, limit)
    return result(request, [deployment_data(row) for row in page], next_cursor=next_cursor)
