from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.pagination import CompactPageLimit
from l10n_platform.api.responses import result
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.runs import RunInput, RunView
from l10n_platform.domain.views import Envelope
from l10n_platform.storage.models import Artifact, AuditEvent, Project, Run, RunStep

router = APIRouter(prefix="/api/admin/v1", tags=["runs"])


def run_data(db, run):
    steps = list(
        db.scalars(select(RunStep).where(RunStep.run_id == run.id).order_by(RunStep.position))
    )
    return {
        "id": run.id,
        "project_id": run.project_id,
        "kind": run.kind,
        "scheduled_platform": (run.spec or {}).get("scheduled_platform"),
        "state": run.state,
        "phase": run.phase,
        "error_code": run.error_code,
        "result": run.result,
        "attempts": run.attempts,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
        "steps": [
            {
                "name": step.name,
                "position": step.position,
                "state": step.state,
                "attempts": step.attempts,
                "error_code": step.error_code,
                "result": step.result,
                "started_at": step.started_at,
                "finished_at": step.finished_at,
            }
            for step in steps
        ],
    }


@router.post("/projects/{project_id}/runs", status_code=202, response_model=Envelope[RunView])
def start_run(project_id: str, body: RunInput, request: Request, db: DB, actor: Actor):
    run = request.app.state.runs.enqueue(db, actor, project_id, body.pool_id, body.locale)
    return result(request, run_data(db, run))


@router.get("/projects/{project_id}/runs", response_model=Envelope[list[RunView]])
def list_runs(
    project_id: str,
    request: Request,
    db: DB,
    actor: Actor,
    limit: CompactPageLimit,
):
    if db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    rows = db.scalars(
        select(Run)
        .where(Run.project_id == project_id)
        .order_by(Run.created_at.desc(), Run.id.desc())
        .limit(limit)
    )
    return result(request, [run_data(db, row) for row in rows])


@router.get("/runs/{run_id}", response_model=Envelope[RunView])
def get_run(run_id: str, request: Request, db: DB, actor: Actor):
    run = db.get(Run, run_id)
    if run is None:
        raise DomainError("NOT_FOUND", 404, "运行不存在")
    data = run_data(db, run)
    if run.error_code == "INTERNAL_ERROR":
        event = db.scalar(
            select(AuditEvent)
            .where(
                AuditEvent.project_id == run.project_id,
                AuditEvent.target == run.id,
                AuditEvent.event == "LOCALIZATION_RUN_FAILED",
            )
            .order_by(AuditEvent.time.desc(), AuditEvent.id.desc())
            .limit(1)
        )
        if event and event.redacted_json.get("code") == "INTERNAL_ERROR":
            data["diagnostic"] = event.redacted_json.get("diagnostic")
    return result(request, data)


@router.post("/runs/{run_id}/cancel", response_model=Envelope[RunView])
def cancel_run(run_id: str, request: Request, db: DB, actor: Actor):
    db.commit()
    request.app.state.runs.cancel(run_id, actor.id)
    with request.app.state.sessions() as fresh:
        run = fresh.get(Run, run_id)
        if run is None:
            raise DomainError("NOT_FOUND", 404, "运行不存在")
        return result(request, run_data(fresh, run))


@router.post("/runs/{run_id}/retry", status_code=202, response_model=Envelope[RunView])
def retry_run(run_id: str, request: Request, db: DB, actor: Actor):
    run = request.app.state.runs.retry(db, actor, run_id)
    return result(request, run_data(db, run))


@router.get("/runs/{run_id}/preview/{platform}", response_class=StreamingResponse)
def download_preview(
    run_id: str, platform: Literal["android", "windows"], request: Request, db: DB, actor: Actor
):
    run = db.get(Run, run_id)
    result = (run.spec.get(f"{platform}_preview_build") or {}) if run else {}
    artifact_id = result.get("artifact_id")
    artifact = db.get(Artifact, artifact_id) if artifact_id else None
    if (
        artifact is None
        or artifact.project_id != run.project_id
        or artifact.visibility != "private"
        or artifact.kind != "installer"
        or artifact.sha256 != result.get("sha256")
    ):
        raise DomainError("NOT_FOUND", 404, "预览安装包不存在")
    handle = request.app.state.artifact_store.open_verified(artifact)

    def content():
        with handle:
            while chunk := handle.read(request.app.state.settings.artifact_chunk_bytes):
                yield chunk

    filename = "app-release.apk" if platform == "android" else "installer.exe"
    return StreamingResponse(
        content(),
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(artifact.size),
        },
    )
