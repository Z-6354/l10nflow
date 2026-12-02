import hashlib
import hmac
import time

from fastapi import APIRouter, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor, Expected
from l10n_platform.api.responses import result
from l10n_platform.application.idempotency import remember, replay
from l10n_platform.domain.config import canonical_json
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.network import NetworkProfileInput, NetworkProfileView, ProbeView
from l10n_platform.domain.views import Envelope
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import NetworkProfile, NetworkProfileRevision, new_id

router = APIRouter(prefix="/api/admin/v1/network", tags=["network"])


def profile_data(db, row):
    revision = db.scalar(
        select(NetworkProfileRevision).where(
            NetworkProfileRevision.profile_id == row.id,
            NetworkProfileRevision.revision == row.head_revision,
        )
    )
    return {
        "id": row.id,
        "name": row.name,
        "revision": row.head_revision,
        "ref": f"{row.id}@{row.head_revision}",
        **revision.content_json,
        "enabled": row.enabled,
        "authenticated": revision.secret_id is not None,
        "health": row.health,
        "last_code": row.last_code,
        "last_probe_at": row.last_probe_at,
    }


def add_revision(db, vault, row, body):
    value = body.model_dump(exclude={"auth", "name"})
    secret_id = None
    if body.auth:
        secret_id = vault.put(
            db,
            "proxy",
            row.id,
            {
                "username": body.auth.username.get_secret_value(),
                "password": body.auth.password.get_secret_value(),
            },
        )
    db.add(
        NetworkProfileRevision(
            profile_id=row.id,
            revision=row.head_revision,
            content_json=value,
            secret_id=secret_id,
            created_at=int(time.time()),
        )
    )
    row.health, row.last_code, row.last_probe_at = "UNTESTED", None, None
    db.flush()


@router.get("/profiles", response_model=Envelope[list[NetworkProfileView]])
def profiles(request: Request, db: DB, actor: Actor):
    return result(
        request,
        [
            profile_data(db, row)
            for row in db.scalars(select(NetworkProfile).order_by(NetworkProfile.name))
        ],
    )


@router.post("/profiles", status_code=201, response_model=Envelope[NetworkProfileView])
def create_profile(body: NetworkProfileInput, request: Request, db: DB, actor: Actor):
    vault = request.app.state.vault
    key, scope = request.headers.get("Idempotency-Key"), f"{actor.id}:network-profiles"
    payload = body.model_dump(mode="json")
    if body.auth:
        sensitive = [body.auth.username.get_secret_value(), body.auth.password.get_secret_value()]
        payload["auth"] = hmac.new(
            vault.key(), canonical_json(sensitive).encode(), hashlib.sha256
        ).hexdigest()
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    row = NetworkProfile(id=new_id(), name=body.name.strip(), head_revision=1, enabled=True)
    if not row.name:
        raise DomainError("CONFIG_INVALID", 422, "网络出口名称不能为空")
    db.add(row)
    db.flush()
    add_revision(db, vault, row, body)
    data = profile_data(db, row)
    remember(db, scope, key, payload, data, 201)
    audit(db, actor.id, "NETWORK_PROFILE_CREATED", row.id)
    return result(request, data)


@router.post(
    "/profiles/{identity}/revisions", status_code=201, response_model=Envelope[NetworkProfileView]
)
def revise_profile(
    identity: str,
    body: NetworkProfileInput,
    request: Request,
    db: DB,
    actor: Actor,
    expected: Expected,
):
    row = db.get(NetworkProfile, identity)
    if not row:
        raise DomainError("NOT_FOUND", 404, "网络出口不存在")
    if row.head_revision != expected:
        raise DomainError("PRECONDITION_FAILED", 412, "网络出口已更新，请重新加载")
    if not body.name.strip():
        raise DomainError("CONFIG_INVALID", 422, "网络出口名称不能为空")
    row.head_revision += 1
    row.name = body.name.strip()
    add_revision(db, request.app.state.vault, row, body)
    audit(db, actor.id, "NETWORK_PROFILE_REVISED", row.id, details={"revision": row.head_revision})
    return result(request, profile_data(db, row))


@router.post("/profiles/{identity}/enable", response_model=Envelope[NetworkProfileView])
def enable_profile(identity: str, request: Request, db: DB, actor: Actor):
    return toggle(identity, True, request, db, actor)


@router.post("/profiles/{identity}/disable", response_model=Envelope[NetworkProfileView])
def disable_profile(identity: str, request: Request, db: DB, actor: Actor):
    return toggle(identity, False, request, db, actor)


def toggle(identity, enabled, request, db, actor):
    row = db.get(NetworkProfile, identity)
    if not row:
        raise DomainError("NOT_FOUND", 404, "网络出口不存在")
    row.enabled, row.health = enabled, "UNTESTED" if enabled else "DISABLED"
    audit(
        db, actor.id, "NETWORK_PROFILE_ENABLED" if enabled else "NETWORK_PROFILE_DISABLED", row.id
    )
    return result(request, profile_data(db, row))


@router.post("/profiles/{identity}/probe", response_model=Envelope[ProbeView])
def probe_profile(identity: str, request: Request, db: DB, actor: Actor):
    row = db.get(NetworkProfile, identity)
    if not row or not row.enabled:
        raise DomainError("NETWORK_UNAVAILABLE", 409, "网络出口不存在或已停用")
    settings = request.app.state.settings
    now = int(time.time())
    if row.last_probe_at and now - row.last_probe_at < settings.network_probe_cooldown_seconds:
        raise DomainError("RATE_LIMITED", 429, "请稍后再次测试出口", retryable=True)
    snapshot = {
        "mode": "proxy_required",
        "profiles": [{"id": identity, "revision": row.head_revision}],
    }
    # Reserve this probe before releasing the transaction, so concurrent probes are throttled.
    row.last_probe_at = now
    db.commit()
    factory = request.app.state.github.network_factory
    network = factory(request.app.state.sessions, request.app.state.vault, snapshot)
    checks, code = {"github_api": False, "download": False, "range": False}, None
    try:
        response = network.request("GET", request.app.state.settings.github_api_base_url + "/meta")
        checks["github_api"] = response.status_code == 200
        response = network.request(
            "GET",
            settings.network_probe_download_url,
            headers={"Range": "bytes=0-31"},
            maximum_bytes=settings.network_probe_max_bytes,
        )
        checks["download"] = response.status_code in (200, 206)
        checks["range"] = response.status_code == 206 and response.headers.get(
            "content-range", ""
        ).startswith("bytes 0-31/")
        if not all(checks.values()):
            code = (
                "RANGE_UNCONFIRMED"
                if checks["github_api"] and checks["download"]
                else "PROBE_FAILED"
            )
    except DomainError as exc:
        code = exc.code
    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    row = db.get(NetworkProfile, identity, populate_existing=True)
    state = (
        "HEALTHY" if all(checks.values()) else "DEGRADED" if checks["github_api"] else "UNAVAILABLE"
    )
    if not row.enabled:
        state = "DISABLED"
    elif row.head_revision != snapshot["profiles"][0]["revision"]:
        state, code = "SUPERSEDED", "PROFILE_REVISION_CHANGED"
    else:
        row.health, row.last_code, row.last_probe_at = state, code, now
    audit(
        db,
        actor.id,
        "NETWORK_PROFILE_PROBED",
        identity,
        details={"state": state, "code": code, "checks": checks},
    )
    return result(request, {"state": state, "code": code, "checked_at": now, "checks": checks})
