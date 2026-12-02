from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.application.github_service import CALLBACK_PATH, OAUTH_COOKIE
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.network import (
    GithubAuthorizeInput,
    GithubAuthorizeView,
    GithubConnectionView,
    GithubStatusView,
    PreflightInput,
    PreflightView,
)
from l10n_platform.domain.views import Envelope
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import GithubConnection, Operation, RepositoryJob

router = APIRouter(prefix="/api/admin/v1/github", tags=["github"])


def connection_data(row):
    return {
        "id": row.id,
        "login": row.login,
        "owner": row.owner,
        "installation_id": row.installation_id,
        "enabled": row.enabled,
        "capabilities": row.capability_snapshot,
        "expires_at": row.expires_at,
    }


@router.get("/status", response_model=Envelope[GithubStatusView])
def status(request: Request, actor: Actor):
    return result(request, request.app.state.github.status())


@router.post("/authorize", response_model=Envelope[GithubAuthorizeView])
def authorize(
    body: GithubAuthorizeInput, request: Request, response: Response, db: DB, actor: Actor
):
    data, browser = request.app.state.github.authorize(db, actor, body.installation_id)
    response.set_cookie(
        OAUTH_COOKIE,
        browser,
        httponly=True,
        secure=request.app.state.settings.secure_cookies,
        samesite="lax",
        max_age=request.app.state.settings.github_oauth_state_ttl_seconds,
        path=CALLBACK_PATH,
    )
    return result(request, data)


@router.get("/callback")
def callback(
    request: Request,
    state: Annotated[str, Query(min_length=24, max_length=256)],
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=256)] = None,
):
    if error or not code:
        raise DomainError("GITHUB_AUTH_FAILED", 409, "GitHub 未完成授权，请重新连接")
    request.app.state.github.callback(state, code, request.cookies.get(OAUTH_COOKIE))
    response = RedirectResponse(
        request.app.state.settings.github_oauth_success_redirect, status_code=303
    )
    response.delete_cookie(OAUTH_COOKIE, path=CALLBACK_PATH)
    return response


@router.get("/connections", response_model=Envelope[list[GithubConnectionView]])
def connections(request: Request, db: DB, actor: Actor):
    return result(request, [connection_data(row) for row in db.scalars(select(GithubConnection))])


@router.post("/connections/{identity}/preflight", response_model=Envelope[PreflightView])
def preflight(identity: str, body: PreflightInput, request: Request, db: DB, actor: Actor):
    # No request transaction is held across token refresh or external calls.
    db.commit()
    report = request.app.state.github.preflight(identity, body.owner)
    with request.app.state.sessions.begin() as audit_db:
        audit(
            audit_db,
            actor.id,
            "GITHUB_PREFLIGHT_COMPLETED",
            identity,
            details={"ready": report["ready"], "missing": report["missing"]},
        )
    return result(request, report)


@router.delete("/connections/{identity}", status_code=204)
def revoke(identity: str, request: Request, db: DB, actor: Actor):
    row = db.get(GithubConnection, identity)
    if not row:
        raise DomainError("NOT_FOUND", 404, "GitHub 连接不存在")
    row.enabled = False
    request.app.state.vault.revoke(db, row.secret_id)
    jobs = list(db.scalars(select(RepositoryJob).where(RepositoryJob.connection_id == identity)))
    for job in jobs:
        operation = db.get(Operation, job.operation_id)
        if operation.state in ("SUCCEEDED", "FAILED", "CANCELLED"):
            continue
        job.request_cancelled = True
        job.lease_token += 1
        job.lease_expires_at = 0
        operation.state, operation.code = "CONFIG_BLOCKED", "CREDENTIAL_REVOKED"
    audit(db, actor.id, "GITHUB_CONNECTION_REVOKED", identity)
