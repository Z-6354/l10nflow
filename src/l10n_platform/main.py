import ipaddress
import logging
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from starlette.exceptions import HTTPException

from l10n_platform.adapters.storage.r2 import R2Client
from l10n_platform.api.ratelimit import FixedWindowLimiter
from l10n_platform.api.routes import (
    auth,
    builds,
    configs,
    deployments,
    downloads,
    github,
    github_webhook,
    metrics,
    network,
    platform_releases,
    projects,
    public,
    r2_uploads,
    releases,
    resources,
    runs,
    stats,
    templates,
)
from l10n_platform.application.build_service import BuildService
from l10n_platform.application.deploy_service import DeployService
from l10n_platform.application.github_service import GithubService
from l10n_platform.application.platform_release_service import PlatformReleaseService
from l10n_platform.application.project_service import ProjectService
from l10n_platform.application.run_service import RunService
from l10n_platform.application.translation_service import TranslationService
from l10n_platform.artifacts.store import ArtifactStore
from l10n_platform.domain.errors import DomainError
from l10n_platform.release.service import ReleaseService
from l10n_platform.security.secrets import SecretVault
from l10n_platform.settings import Settings
from l10n_platform.storage.db import SCHEMA_VERSION, check_schema, make_engine, session_factory
from l10n_platform.templates.registry import TemplateRegistry
from l10n_platform.translation.extractor import ExtractorBridge, MissingExtractor

logger = logging.getLogger("l10nflow")
request_logger = logging.getLogger("l10nflow.request")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = make_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(app):
        check_schema(engine)
        app.state.deploy_service.recover_interrupted(manual_only=True)
        yield
        engine.dispose()

    app = FastAPI(
        title="L10nFlow Admin API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = session_factory(engine)
    app.state.vault = SecretVault(settings.master_key_file)
    app.state.github = GithubService(app.state.sessions, app.state.vault, settings)
    app.state.project_service = ProjectService(
        app.state.sessions, app.state.github, app.state.vault, settings
    )
    app.state.translation_service = TranslationService(
        app.state.sessions, app.state.vault, settings
    )
    app.state.extractor = (
        ExtractorBridge(settings.extractor_bridge, timeout=settings.extractor_timeout_seconds)
        if settings.extractor_bridge
        else MissingExtractor()
    )
    app.state.runs = RunService(
        app.state.sessions,
        app.state.vault,
        settings,
        extractor=app.state.extractor,
        translation_service=app.state.translation_service,
    )
    app.state.artifact_store = ArtifactStore(
        settings.artifact_root, settings.artifact_min_free_bytes, settings=settings
    )
    app.state.r2 = R2Client(settings)
    app.state.releases = ReleaseService(app.state.sessions, settings, app.state.artifact_store)
    app.state.templates = TemplateRegistry()
    app.state.build_service = BuildService(app.state.sessions, app.state.artifact_store, settings)
    app.state.deploy_service = DeployService(app.state.sessions, settings, app.state.artifact_store)
    app.state.platform_releases = PlatformReleaseService(
        app.state.sessions, settings, app.state.artifact_store, app.state.releases
    )
    app.state.runs.platform_releases = app.state.platform_releases
    started = time.monotonic()
    app.state.bootstrap_available = lambda: bool(
        settings.bootstrap_token
        and len(settings.bootstrap_token.get_secret_value()) >= 24
        and time.monotonic() - started < settings.bootstrap_ttl_seconds
    )
    app.state.limiter = FixedWindowLimiter(
        settings.rate_limit_max_identities, window_seconds=settings.rate_limit_window_seconds
    )
    app.state.trusted_proxies = settings.trusted_proxy_set()

    def problem(request, code, status, title, retryable=False):
        return JSONResponse(
            status_code=status,
            media_type="application/problem+json",
            content={
                "type": f"urn:localization-platform:problem:{code.lower().replace('_', '-')}",
                "title": title,
                "status": status,
                "code": code,
                "trace_id": request.state.request_id,
                "retryable": retryable,
                "next_retry_at": None,
            },
        )

    def finish(request, response):
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if request.url.path.startswith("/api/admin/"):
            response.headers["Cache-Control"] = "no-store"
        if not request.url.path.startswith("/health/"):
            started = getattr(request.state, "started", None)
            duration = (time.perf_counter() - started) * 1000 if started else 0
            safe_path = "".join(
                char if 32 <= ord(char) < 127 else "?" for char in request.url.path
            )[:512]
            request_logger.info(
                "request method=%s path=%s status=%s duration_ms=%.1f trace=%s",
                request.method,
                safe_path,
                response.status_code,
                duration,
                request.state.request_id,
            )
        return response

    def client_identity(request):
        direct = request.client.host if request.client else "unknown"
        if not settings.trust_proxy_headers:
            return direct
        try:
            direct_ip = str(ipaddress.ip_address(direct))
        except ValueError:
            return direct
        trusted = app.state.trusted_proxies
        if direct_ip not in trusted:
            return direct
        forwarded = request.headers.get("x-forwarded-for", "")
        if not forwarded or len(forwarded) > 1024:
            return direct
        parts = [part.strip() for part in forwarded.split(",")]
        if not parts or len(parts) > 20 or any(not part for part in parts):
            return direct
        addresses = []
        for part in parts:
            try:
                addresses.append(str(ipaddress.ip_address(part)))
            except ValueError:
                # The whole chain must be valid; do not pick a later entry from
                # a partially malformed header.
                return direct
        for address in reversed(addresses):
            if address in trusted:
                continue
            return address
        return direct

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        request.state.request_id = str(uuid4())
        request.state.started = time.perf_counter()
        path = request.url.path
        try:
            bucket, limit = None, 0
            if path.startswith("/downloads/"):
                bucket, limit = "downloads", settings.download_rate_limit_per_minute
            elif path.startswith("/api/public/"):
                bucket, limit = "public", settings.public_rate_limit_per_minute
            if bucket and limit > 0:
                allowed, retry_after = app.state.limiter.allow(
                    bucket, client_identity(request), limit
                )
                if not allowed:
                    response = problem(request, "RATE_LIMITED", 429, "请求过于频繁", True)
                    response.headers["Retry-After"] = str(retry_after)
                    return finish(request, response)
            # Bound JSON bodies, including requests without a Content-Length header.
            if request.method in ("POST", "PUT", "PATCH"):
                size = 0
                chunks = []
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > 262144:
                        return finish(
                            request,
                            problem(
                                request,
                                "PAYLOAD_TOO_LARGE",
                                413,
                                "请求内容超过大小限制",
                            ),
                        )
                    chunks.append(chunk)
                request._body = b"".join(chunks)
            response = await call_next(request)
        except Exception as exc:
            # Keep one request log entry and the trace header even for unhandled errors.
            logger.error(
                "Unhandled failure trace=%s class=%s",
                request.state.request_id,
                type(exc).__name__,
            )
            response = problem(request, "INTERNAL_ERROR", 500, "操作失败，请使用跟踪编号排查")
        return finish(request, response)

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        return problem(request, exc.code, exc.status, exc.title, exc.retryable)

    async def validation_error(request, exc):
        # Never echo Pydantic input/context: they can contain passwords or API keys.
        return problem(request, "CONFIG_INVALID", 422, "输入无效，请检查字段、格式和取值范围")

    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(ValidationError, validation_error)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        code = "METHOD_NOT_ALLOWED" if exc.status_code == 405 else "HTTP_ERROR"
        response = problem(request, code, exc.status_code, "请求方法或地址不可用")
        if exc.headers and "Allow" in exc.headers:
            response.headers["Allow"] = exc.headers["Allow"]
        return response

    @app.exception_handler(IntegrityError)
    async def integrity_error(request, exc):
        return problem(request, "CONFLICT", 409, "数据冲突，请重新加载")

    @app.exception_handler(OperationalError)
    async def storage_error(request, exc):
        return problem(request, "STORAGE_UNAVAILABLE", 503, "存储暂不可用", True)

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        logger.error(
            "Unhandled failure trace=%s class=%s", request.state.request_id, type(exc).__name__
        )
        return problem(request, "INTERNAL_ERROR", 500, "操作失败，请使用跟踪编号排查")

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        check_schema(engine)
        return {"status": "ready", "schema_version": SCHEMA_VERSION, "milestone": "M7-local"}

    app.include_router(auth.router)
    app.include_router(projects.router)
    app.include_router(configs.router)
    app.include_router(network.router)
    app.include_router(github.router)
    app.include_router(github_webhook.router)
    app.include_router(resources.router)
    app.include_router(templates.router)
    app.include_router(releases.router)
    app.include_router(platform_releases.router)
    app.include_router(builds.router)
    app.include_router(deployments.router)
    app.include_router(runs.router)
    app.include_router(stats.router)
    app.include_router(public.router)
    app.include_router(downloads.router)
    app.include_router(r2_uploads.router)
    app.include_router(metrics.router)

    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str, request: Request):
        if path.startswith(("api/", "internal/", "downloads/", "health/")):
            return problem(request, "NOT_FOUND", 404, "接口不存在")
        root = settings.web_dist.resolve()
        asset = (root / path).resolve()
        if not asset.is_relative_to(root):
            return problem(request, "NOT_FOUND", 404, "页面不存在")
        if asset.is_file():
            return FileResponse(asset)
        if path.startswith("assets/") or "." in path.split("/")[-1]:
            return problem(request, "NOT_FOUND", 404, "文件不存在")
        if (root / "index.html").is_file():
            return FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})
        return problem(request, "WEB_NOT_BUILT", 503, "请先构建 Web 管理界面")

    return app
