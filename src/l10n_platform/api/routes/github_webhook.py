import hmac
import json
import time

from fastapi import APIRouter, Request, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.application.config_service import effective_config
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project, ProjectSchedule
from l10n_platform.storage.transactions import write_transaction

PATH = "/api/webhooks/github"
router = APIRouter()


def wake_projects(sessions, repository, cooldown_seconds):
    with write_transaction(sessions) as db:
        projects = db.scalars(select(Project).where(Project.enabled.is_(True)))
        for project in projects:
            if repository_name(project.upstream_url) != repository:
                continue
            schedule = effective_config(db, project.id)["schedule"]["content"] or {}
            if not schedule.get("enabled"):
                continue
            row = db.get(ProjectSchedule, project.id)
            if row is None:
                db.add(ProjectSchedule(project_id=project.id, next_discovery_at=0))
            elif row.state == "RUNNING":
                row.wake_pending = True
            else:
                # Repeated deliveries can accelerate a check at most once per cooldown.
                due = max(int(time.time()), row.last_discovery_at + cooldown_seconds)
                row.next_discovery_at = min(row.next_discovery_at, due)


@router.post(PATH, status_code=204, include_in_schema=False)
async def github_webhook(request: Request):
    settings = request.app.state.settings
    secret = settings.github_webhook_secret
    if not secret or not secret.get_secret_value():
        raise DomainError("NOT_FOUND", 404, "Webhook 尚未启用")
    body = await request.body()
    expected = (
        b"sha256=" + hmac.digest(secret.get_secret_value().encode(), body, "sha256").hex().encode()
    )
    signature = request.headers.get("x-hub-signature-256", "").encode("latin-1")
    if not hmac.compare_digest(signature, expected):
        raise DomainError("WEBHOOK_SIGNATURE_INVALID", 403, "Webhook 签名无效")
    if request.headers.get("x-github-event") == "release":
        try:
            payload = json.loads(body)
            action = payload["action"]
            repository = payload["repository"]["full_name"]
            if not isinstance(repository, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise DomainError("WEBHOOK_INVALID", 400, "Webhook 数据无效") from None
        if action in ("published", "released"):
            await run_in_threadpool(
                wake_projects,
                request.app.state.sessions,
                repository.lower(),
                settings.discovery_webhook_cooldown_seconds,
            )
    return Response(status_code=204)
