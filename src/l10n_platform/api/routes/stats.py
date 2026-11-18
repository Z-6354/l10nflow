from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.domain.release import DownloadStatView, UsageStatView
from l10n_platform.domain.views import Envelope
from l10n_platform.storage.models import DownloadEvent, UsageEvent

router = APIRouter(prefix="/api/admin/v1/stats", tags=["stats"])


@router.get("/usage", response_model=Envelope[list[UsageStatView]])
def usage(
    request: Request,
    db: DB,
    actor: Actor,
    project_id: str | None = None,
    since: int | None = Query(default=None, ge=0),
    until: int | None = Query(default=None, ge=0),
):
    query = select(
        UsageEvent.model_id,
        UsageEvent.usage_status,
        func.count(),
        func.coalesce(func.sum(UsageEvent.input_tokens), 0),
        func.coalesce(func.sum(UsageEvent.output_tokens), 0),
        func.coalesce(func.sum(UsageEvent.cached_tokens), 0),
    ).group_by(UsageEvent.model_id, UsageEvent.usage_status)
    if project_id:
        query = query.where(UsageEvent.project_id == project_id)
    if since is not None:
        query = query.where(UsageEvent.created_at >= since)
    if until is not None:
        query = query.where(UsageEvent.created_at <= until)
    rows = db.execute(query).all()
    return result(
        request,
        [
            {
                "model_id": row[0],
                "usage_status": row[1],
                "calls": row[2],
                "input_tokens": row[3],
                "output_tokens": row[4],
                "cached_tokens": row[5],
            }
            for row in rows
        ],
    )


@router.get("/downloads", response_model=Envelope[list[DownloadStatView]])
def downloads(
    request: Request,
    db: DB,
    actor: Actor,
    artifact_id: str | None = Query(default=None, max_length=36),
    since: int | None = Query(default=None, ge=0),
    until: int | None = Query(default=None, ge=0),
):
    query = select(
        DownloadEvent.artifact_id,
        DownloadEvent.outcome,
        func.count(),
        func.coalesce(func.sum(DownloadEvent.bytes), 0),
    ).group_by(DownloadEvent.artifact_id, DownloadEvent.outcome)
    if artifact_id:
        query = query.where(DownloadEvent.artifact_id == artifact_id)
    if since is not None:
        query = query.where(DownloadEvent.created_at >= since)
    if until is not None:
        query = query.where(DownloadEvent.created_at <= until)
    rows = db.execute(query).all()
    return result(
        request,
        [
            {"artifact_id": row[0], "outcome": row[1], "requests": row[2], "bytes": row[3]}
            for row in rows
        ],
    )
