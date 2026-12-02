from fastapi import APIRouter, Query, Request, Response

from l10n_platform.api.dependencies import DB, Actor, Expected
from l10n_platform.api.pagination import StandardPageLimit
from l10n_platform.api.responses import result
from l10n_platform.application import config_service as service
from l10n_platform.application.idempotency import remember, replay
from l10n_platform.domain.config import (
    CONFIG_TYPES,
    ConfigImport,
    ConfigInput,
    ConfigKind,
    ConfigRevisionInput,
    validate_config,
)
from l10n_platform.domain.views import ConfigView, EffectiveItem, Envelope

router = APIRouter(prefix="/api/admin/v1", tags=["configs"])


@router.get("/configs/schemas")
def schemas(request: Request, actor: Actor):
    return result(
        request, {kind: model.model_json_schema() for kind, model in CONFIG_TYPES.items()}
    )


@router.get("/configs/defaults")
def defaults(request: Request, db: DB, actor: Actor, project_id: str | None = None):
    from l10n_platform.domain.config import (
        ScheduleConfig,
        TemplateConfig,
        TranslationConfig,
    )
    from l10n_platform.domain.errors import DomainError
    from l10n_platform.policies import LOCALIZATION, T3
    from l10n_platform.storage.models import Project

    locale = LOCALIZATION.default_locale
    if project_id is not None:
        project = db.get(Project, project_id)
        if project is None:
            raise DomainError("NOT_FOUND", 404, "项目不存在")
        onboarding_locale = (
            project.onboarding.get("locale") if isinstance(project.onboarding, dict) else None
        )
        if isinstance(onboarding_locale, str) and onboarding_locale:
            locale = onboarding_locale
        elif project.adapter_id == "t3code":
            locale = T3.locale
    return result(
        request,
        {
            "translation": TranslationConfig(locale=locale).model_dump(),
            "schedule": ScheduleConfig().model_dump(),
            "template": TemplateConfig().model_dump(),
            "network": {
                key: {"mode": "proxy_required", "profile_refs": []}
                for key in ("github", "models", "build_deps")
            },
        },
    )


@router.post("/configs/validate")
def validate(body: ConfigInput, request: Request, actor: Actor):
    return result(request, {"valid": True, "content": validate_config(body.kind, body.content)})


def write_revision(request, db, actor, project_id, kind, body, expected):
    scope = f"{actor.id}:configs:{project_id or 'global'}:{kind}"
    key = request.headers.get("Idempotency-Key")
    payload = {"body": body.model_dump(), "expected": expected}
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached, revision=cached["revision"])
    data = service.append_revision(db, actor.id, project_id, kind, body.content, expected)
    remember(db, scope, key, payload, data, 201)
    return result(request, data, revision=data["revision"])


@router.post(
    "/projects/{project_id}/configs/{kind}/revisions",
    status_code=201,
    response_model=Envelope[ConfigView],
)
def append_project(
    project_id: str,
    kind: ConfigKind,
    body: ConfigRevisionInput,
    request: Request,
    db: DB,
    actor: Actor,
    expected: Expected,
):
    return write_revision(request, db, actor, project_id, kind, body, expected)


@router.post("/configs/{kind}/revisions", status_code=201, response_model=Envelope[ConfigView])
def append_global(
    kind: ConfigKind,
    body: ConfigRevisionInput,
    request: Request,
    db: DB,
    actor: Actor,
    expected: Expected,
):
    return write_revision(request, db, actor, None, kind, body, expected)


@router.get("/configs/export", response_model=Envelope[ConfigView])
def export(
    request: Request,
    response: Response,
    db: DB,
    actor: Actor,
    kind: ConfigKind,
    project_id: str | None = None,
):
    data = service.get_head(db, project_id, kind)
    response.headers["ETag"] = f'"{data["revision"]}"'
    return result(request, data, revision=data["revision"])


@router.post("/configs/import", status_code=201, response_model=Envelope[ConfigView])
def import_config(body: ConfigImport, request: Request, db: DB, actor: Actor, expected: Expected):
    return write_revision(request, db, actor, body.project_id, body.kind, body, expected)


@router.get("/configs/effective", response_model=Envelope[dict[str, EffectiveItem]])
def global_effective(request: Request, db: DB, actor: Actor):
    return result(request, service.effective_config(db, None))


@router.get(
    "/projects/{project_id}/configs/effective", response_model=Envelope[dict[str, EffectiveItem]]
)
def project_effective(project_id: str, request: Request, db: DB, actor: Actor):
    return result(request, service.effective_config(db, project_id))


@router.get("/configs/{kind}/history", response_model=Envelope[list[ConfigView]])
def config_history(
    kind: ConfigKind,
    request: Request,
    db: DB,
    actor: Actor,
    limit: StandardPageLimit,
    project_id: str | None = None,
    before: int = Query(2147483647, ge=1),
):
    rows = service.history(db, project_id, kind, before, limit + 1)
    return result(
        request,
        rows[:limit],
        next_cursor=rows[limit - 1]["revision"] if len(rows) > limit else None,
    )
