import time

from fastapi import APIRouter, Request, Response
from sqlalchemy import case, func, select, text

from l10n_platform.api.dependencies import DB, Actor, Expected
from l10n_platform.api.pagination import OverviewPageLimit, StandardPageLimit
from l10n_platform.api.responses import result
from l10n_platform.application.idempotency import remember, replay
from l10n_platform.application.onboarding import (
    canonical_repository,
    inspect_repository,
    queue_onboarding,
)
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.network import RepositorySetupInput
from l10n_platform.domain.projects import (
    OnboardInput,
    ProjectInput,
    ProjectPatch,
    RepositoryInspection,
)
from l10n_platform.domain.views import (
    Envelope,
    OperationView,
    ProjectAccepted,
    ProjectOverview,
    ProjectView,
)
from l10n_platform.security.auth import audit, identify
from l10n_platform.storage.models import (
    Operation,
    Project,
    RepositoryBinding,
    RepositoryJob,
    Run,
    UsageEvent,
)

router = APIRouter(prefix="/api/admin/v1", tags=["projects"])


def project_data(row):
    return {
        "id": row.id,
        "slug": row.slug,
        "name": row.name,
        "adapter_id": row.adapter_id,
        "upstream_url": row.upstream_url,
        "owner": row.owner,
        "repo_name": row.repo_name,
        "platforms": row.platforms,
        "enabled": row.enabled,
        "row_version": row.row_version,
        "source_visibility": row.source_visibility,
        "artifact_visibility": row.artifact_visibility,
        "page_visibility": row.page_visibility,
        "created_at": row.created_at,
    }


@router.post("/projects", status_code=202, response_model=Envelope[ProjectAccepted])
def create(body: ProjectInput, request: Request, db: DB, actor: Actor):
    if body.adapter_id != "t3code":
        raise DomainError("CONFIG_INVALID", 422, "通用语言文件项目请通过自动接入登记")
    key = request.headers.get("Idempotency-Key")
    scope = f"{actor.id}:projects"
    payload = body.model_dump()
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    if db.scalar(select(Project.id).where(Project.slug == body.slug)):
        raise DomainError("PROJECT_CONFLICT", 409, "项目标识已经存在")
    project = Project(
        **body.model_dump(exclude={"repo_name"}),
        repo_name=body.repo_name or f"{body.slug}-localization",
        created_at=int(time.time()),
    )
    db.add(project)
    db.flush()
    operation = Operation(project_id=project.id, created_at=int(time.time()))
    db.add(operation)
    db.flush()
    data = {"project_id": project.id, "operation_id": operation.id, "state": "PENDING"}
    remember(db, scope, key, payload, data, 202)
    audit(db, actor.id, "PROJECT_REGISTERED", project.id, project.id)
    return result(request, data)


@router.get("/projects", response_model=Envelope[list[ProjectView]])
def list_projects(
    request: Request, db: DB, actor: Actor, limit: StandardPageLimit, cursor: str = ""
):
    rows = list(
        db.scalars(select(Project).where(Project.id > cursor).order_by(Project.id).limit(limit + 1))
    )
    return result(
        request,
        [project_data(p) for p in rows[:limit]],
        next_cursor=rows[limit - 1].id if len(rows) > limit else None,
    )


@router.get("/projects/overview", response_model=Envelope[list[ProjectOverview]])
def overview(request: Request, db: DB, actor: Actor, limit: OverviewPageLimit, cursor: str = ""):
    projects = db.scalars(
        select(Project).where(Project.id > cursor).order_by(Project.id).limit(limit + 1)
    ).all()
    page = projects[:limit]
    ids = [project.id for project in page]
    platform = Run.spec["scheduled_platform"].as_string()
    latest = (
        select(
            Run.project_id,
            Run.id,
            platform.label("platform"),
            Run.state,
            Run.phase,
            func.row_number()
            .over(
                partition_by=(Run.project_id, platform),
                order_by=(Run.created_at.desc(), Run.id.desc()),
            )
            .label("rank"),
        )
        .where(Run.project_id.in_(ids))
        .subquery()
    )
    runs = {identity: [] for identity in ids}
    for row in db.execute(select(latest).where(latest.c.rank == 1).order_by(latest.c.platform)):
        runs[row.project_id].append(
            {"id": row.id, "platform": row.platform, "state": row.state, "phase": row.phase}
        )
    usage = {
        pid: (tokens, unknown)
        for pid, tokens, unknown in db.execute(
            select(
                UsageEvent.project_id,
                func.sum(
                    case(
                        (
                            UsageEvent.usage_status == "REAL",
                            UsageEvent.input_tokens + UsageEvent.output_tokens,
                        ),
                        else_=0,
                    )
                ),
                func.sum(case((UsageEvent.usage_status == "UNKNOWN", 1), else_=0)),
            )
            .where(UsageEvent.project_id.in_(ids))
            .group_by(UsageEvent.project_id)
        )
    }
    return result(
        request,
        [
            {
                "project_id": p.id,
                "name": p.name,
                "runs": runs[p.id],
                "known_tokens": usage.get(p.id, (0, 0))[0],
                "unknown_calls": usage.get(p.id, (0, 0))[1],
            }
            for p in page
        ],
        next_cursor=page[-1].id if len(projects) > limit else None,
    )


@router.get("/projects/onboard/options")
def onboard_options(request: Request, actor: Actor):
    from l10n_platform.policies import LOCALIZATION, T3, locale_name

    default_locale = LOCALIZATION.default_locale
    t3_locale = T3.locale or default_locale
    codes = list(
        dict.fromkeys([t3_locale, default_locale, *LOCALIZATION.locale_display_names.keys()])
    )
    return result(
        request,
        {
            "default_locale": default_locale,
            "t3_locale": t3_locale,
            "locales": [{"code": code, "label": locale_name(code, native=True)} for code in codes],
        },
    )


@router.get("/projects/inspect", response_model=Envelope[RepositoryInspection])
def inspect(source: str, request: Request, db: DB, actor: Actor):
    github = request.app.state.github
    repository = canonical_repository(source)
    snapshot = github.network_snapshot(db)
    db.commit()
    return result(request, inspect_repository(github.client(snapshot), repository))


@router.post("/projects/onboard", status_code=202, response_model=Envelope[ProjectAccepted])
def onboard(body: OnboardInput, request: Request, db: DB, actor: Actor):
    repository = canonical_repository(body.repository)
    key = request.headers.get("Idempotency-Key")
    scope = f"{actor.id}:onboard"
    payload = {**body.model_dump(), "repository": repository}
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    github = request.app.state.github
    snapshot = github.network_snapshot(db)
    db.commit()
    inspection = inspect_repository(github.client(snapshot), repository)
    db.execute(text("BEGIN IMMEDIATE"))
    current = identify(
        db,
        request.cookies.get(request.app.state.settings.session_cookie_name),
        request.headers.get("X-CSRF-Token"),
        True,
    )
    if current != actor:
        raise DomainError("UNAUTHENTICATED", 401, "管理员会话已变化")
    if github.network_snapshot(db) != snapshot:
        raise DomainError("SOURCE_CONFLICT", 409, "探测期间 GitHub 网络策略已变化，请重试")
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    data = queue_onboarding(db, actor, inspection, body, request.app.state.project_service)
    remember(db, scope, key, payload, data, 202)
    return result(request, data)


@router.get("/projects/{project_id}", response_model=Envelope[ProjectView])
def get_project(project_id: str, request: Request, response: Response, db: DB, actor: Actor):
    project = db.get(Project, project_id)
    if not project:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    response.headers["ETag"] = f'"{project.row_version}"'
    data = project_data(project)
    operation = db.scalar(select(Operation).where(Operation.project_id == project.id))
    data["operation"] = operation_data(operation, db) if operation else None
    return result(request, data)


@router.patch("/projects/{project_id}", response_model=Envelope[ProjectView])
def patch_project(
    project_id: str, body: ProjectPatch, request: Request, db: DB, actor: Actor, expected: Expected
):
    project = db.get(Project, project_id)
    if not project:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    if project.row_version != expected:
        raise DomainError("PRECONDITION_FAILED", 412, "项目已更新，请重新加载")
    if body.enabled:
        operation = db.scalar(select(Operation).where(Operation.project_id == project_id))
        if not operation or operation.state != "SUCCEEDED":
            raise DomainError("CAPABILITY_MISSING", 409, "请先完成 GitHub 建仓与能力预检")
    if body.name is not None:
        if not body.name.strip():
            raise DomainError("CONFIG_INVALID", 422, "项目名称不能为空")
        project.name = body.name.strip()
    if body.enabled is not None:
        project.enabled = body.enabled
    if body.page_visibility is not None:
        project.page_visibility = body.page_visibility
    project.row_version += 1
    audit(db, actor.id, "PROJECT_UPDATED", project_id, project_id)
    return result(request, project_data(project))


def operation_data(row, db):
    job = db.get(RepositoryJob, row.id)
    repository = db.scalar(
        select(RepositoryBinding).where(RepositoryBinding.project_id == row.project_id)
    )
    return {
        "attempts": job.attempts if job else 0,
        "next_retry_at": job.next_retry_at if job and row.state != "SUCCEEDED" else None,
        "repository": {
            "github_repo_id": repository.github_repo_id,
            "url": repository.url,
            "source_digest": repository.source_digest,
            "verified_refs": repository.verified_refs,
        }
        if repository
        else None,
        "id": row.id,
        "project_id": row.project_id,
        "state": row.state,
        "phase": row.phase,
        "code": row.code,
        "created_at": row.created_at,
    }


@router.get("/operations/{operation_id}", response_model=Envelope[OperationView])
def get_operation(operation_id: str, request: Request, db: DB, actor: Actor):
    operation = db.get(Operation, operation_id)
    if not operation:
        raise DomainError("NOT_FOUND", 404, "操作不存在")
    return result(request, operation_data(operation, db))


@router.post(
    "/projects/{project_id}/repository", status_code=202, response_model=Envelope[OperationView]
)
def setup_repository(
    project_id: str, body: RepositorySetupInput, request: Request, db: DB, actor: Actor
):
    key = request.headers.get("Idempotency-Key")
    scope = f"{actor.id}:repository:{project_id}"
    payload = body.model_dump()
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    operation = request.app.state.project_service.enqueue(db, actor, project_id, body.connection_id)
    db.flush()
    data = operation_data(operation, db)
    remember(db, scope, key, payload, data, 202)
    return result(request, data)
