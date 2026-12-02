import secrets
import time

from fastapi import APIRouter, Request, Response

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.projects import LoginInput, SetupInput
from l10n_platform.domain.views import Envelope, IdentityView, SetupStatus
from l10n_platform.security.auth import (
    audit,
    authenticate,
    create_session,
    initialize,
)
from l10n_platform.storage.models import SessionRecord, SystemState

router = APIRouter(prefix="/api/admin/v1", tags=["auth"])


def issue(request, response, db, admin):
    settings = request.app.state.settings
    token, csrf = create_session(db, admin, settings.session_ttl_seconds)
    response.set_cookie(
        settings.session_cookie_name,
        token,
        secure=settings.secure_cookies,
        httponly=True,
        samesite="strict",
        max_age=settings.session_ttl_seconds,
        path="/api/admin/v1",
    )
    response.headers["Cache-Control"] = "no-store"
    return result(request, {"id": admin.id, "login": admin.login, "csrf_token": csrf})


@router.get("/setup/status", response_model=Envelope[SetupStatus])
def setup_status(request: Request, db: DB):
    initialized = db.get(SystemState, 1).initialized
    return result(
        request,
        {
            "initialized": initialized,
            "bootstrap_available": not initialized and request.app.state.bootstrap_available(),
        },
    )


@router.post("/setup", status_code=201, response_model=Envelope[IdentityView])
def setup(body: SetupInput, request: Request, response: Response, db: DB):
    if db.get(SystemState, 1).initialized:
        raise DomainError("ALREADY_INITIALIZED", 409, "系统已经初始化")
    configured = request.app.state.settings.bootstrap_token
    if not request.app.state.bootstrap_available() or not secrets.compare_digest(
        body.bootstrap_token.get_secret_value(), configured.get_secret_value() if configured else ""
    ):
        raise DomainError("BOOTSTRAP_INVALID", 403, "初始化证明无效或已过期")
    admin = initialize(
        db, body.login, body.password.get_secret_value(), settings=request.app.state.settings
    )
    return issue(request, response, db, admin)


@router.post("/sessions", status_code=201, response_model=Envelope[IdentityView])
def login(body: LoginInput, request: Request, response: Response, db: DB):
    admin = authenticate(
        db,
        body.login,
        body.password.get_secret_value(),
        request.client.host if request.client else "local",
        settings=request.app.state.settings,
    )
    return issue(request, response, db, admin)


@router.get("/session", response_model=Envelope[IdentityView])
def current_session(request: Request, db: DB, actor: Actor):
    from l10n_platform.security.auth import hash_token

    csrf = hash_token(request.cookies[request.app.state.settings.session_cookie_name] + ":csrf")
    return result(request, {"id": actor.id, "login": actor.login, "csrf_token": csrf})


@router.delete("/session", status_code=204)
def logout(request: Request, response: Response, db: DB, actor: Actor):
    db.get(SessionRecord, actor.session_hash).revoked_at = int(time.time())
    audit(db, actor.id, "SESSION_REVOKED", "session")
    response.delete_cookie(request.app.state.settings.session_cookie_name, path="/api/admin/v1")
