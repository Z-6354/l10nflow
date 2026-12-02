import hashlib
import time

from fastapi import APIRouter, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor, Expected
from l10n_platform.api.pagination import ApiPageLimit, ResourceCursor, resource_page
from l10n_platform.api.responses import result
from l10n_platform.application.idempotency import remember, replay
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.resources import (
    AccountInput,
    AccountView,
    CredentialInput,
    CredentialView,
    HealthView,
    ModelInput,
    ModelView,
    ProviderInput,
    ProviderView,
    ResourcePoolInput,
    ResourcePoolRevisionInput,
    ResourcePoolView,
)
from l10n_platform.domain.views import Envelope
from l10n_platform.network.resolver import profile_revision
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import (
    Account,
    Credential,
    ModelSpec,
    Project,
    Provider,
    ResourceHealth,
    ResourcePool,
    ResourcePoolRevision,
)

router = APIRouter(prefix="/api/admin/v1", tags=["resources"])


def provider_data(row):
    return {
        "id": row.id,
        "name": row.name,
        "protocol": row.protocol,
        "endpoint": row.endpoint,
        "network_profile_ref": row.network_profile_ref,
        "timeout_seconds": row.timeout_seconds,
    }


def model_data(row):
    return {
        "id": row.id,
        "provider_id": row.provider_id,
        "label": row.label,
        "api_model_id": row.api_model_id,
        "context_tokens": row.context_tokens,
        "max_output_tokens": row.max_output_tokens,
        "capabilities": row.capabilities,
    }


def account_data(row):
    return {
        "id": row.id,
        "provider_id": row.provider_id,
        "label": row.label,
        "quota_group": row.quota_group,
        "status": row.status,
    }


def credential_data(row):
    return {
        "id": row.id,
        "account_id": row.account_id,
        "priority": row.priority,
        "enabled": row.enabled and row.revoked_at is None,
        "fingerprint": row.fingerprint,
    }


def pool_data(db, row):
    revision = db.scalar(
        select(ResourcePoolRevision).where(
            ResourcePoolRevision.pool_id == row.id,
            ResourcePoolRevision.revision == row.head_revision,
        )
    )
    return {
        "id": row.id,
        "name": row.name,
        "project_id": row.project_id,
        "revision": row.head_revision,
        "routes": revision.routes_json,
    }


def check_routes(db, routes):
    for route in routes:
        model = db.get(ModelSpec, route.model_ref)
        if model is None:
            raise DomainError("CONFIG_INVALID", 422, "资源池引用的模型不存在")
        for account_id in route.account_refs:
            account = db.get(Account, account_id)
            if account is None or account.provider_id != model.provider_id:
                raise DomainError("CONFIG_INVALID", 422, "账号与模型供应商不匹配")


@router.get("/providers", response_model=Envelope[list[ProviderView]])
def list_providers(
    request: Request, db: DB, actor: Actor, limit: ApiPageLimit, cursor: ResourceCursor = None
):
    rows, next_cursor = resource_page(db, Provider, (Provider.name, Provider.id), limit, cursor)
    return result(request, [provider_data(row) for row in rows], next_cursor=next_cursor)


@router.post("/providers", status_code=201, response_model=Envelope[ProviderView])
def create_provider(body: ProviderInput, request: Request, db: DB, actor: Actor):
    key, scope = request.headers.get("Idempotency-Key"), f"{actor.id}:providers"
    payload = body.model_dump()
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    if db.scalar(select(Provider.id).where(Provider.name == body.name)):
        raise DomainError("CONFIG_CONFLICT", 409, "供应商名称已存在")
    if body.network_profile_ref:
        profile_revision(db, body.network_profile_ref)
    row = Provider(**payload, created_at=int(time.time()))
    db.add(row)
    db.flush()
    data = provider_data(row)
    remember(db, scope, key, payload, data, 201)
    audit(db, actor.id, "PROVIDER_CREATED", row.id)
    return result(request, data)


@router.get("/models", response_model=Envelope[list[ModelView]])
def list_models(
    request: Request, db: DB, actor: Actor, limit: ApiPageLimit, cursor: ResourceCursor = None
):
    rows, next_cursor = resource_page(db, ModelSpec, (ModelSpec.label, ModelSpec.id), limit, cursor)
    return result(request, [model_data(row) for row in rows], next_cursor=next_cursor)


@router.post("/models", status_code=201, response_model=Envelope[ModelView])
def create_model(body: ModelInput, request: Request, db: DB, actor: Actor):
    if db.get(Provider, body.provider_id) is None:
        raise DomainError("NOT_FOUND", 404, "供应商不存在")
    key, scope = request.headers.get("Idempotency-Key"), f"{actor.id}:models"
    payload = body.model_dump()
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    if db.scalar(
        select(ModelSpec.id).where(
            ModelSpec.provider_id == body.provider_id, ModelSpec.label == body.label
        )
    ):
        raise DomainError("CONFIG_CONFLICT", 409, "模型标签已存在")
    row = ModelSpec(**payload, created_at=int(time.time()))
    db.add(row)
    db.flush()
    data = model_data(row)
    remember(db, scope, key, payload, data, 201)
    audit(db, actor.id, "MODEL_CREATED", row.id)
    return result(request, data)


@router.get("/accounts", response_model=Envelope[list[AccountView]])
def list_accounts(
    request: Request, db: DB, actor: Actor, limit: ApiPageLimit, cursor: ResourceCursor = None
):
    rows, next_cursor = resource_page(db, Account, (Account.label, Account.id), limit, cursor)
    return result(request, [account_data(row) for row in rows], next_cursor=next_cursor)


@router.post("/accounts", status_code=201, response_model=Envelope[AccountView])
def create_account(body: AccountInput, request: Request, db: DB, actor: Actor):
    if db.get(Provider, body.provider_id) is None:
        raise DomainError("NOT_FOUND", 404, "供应商不存在")
    key, scope = request.headers.get("Idempotency-Key"), f"{actor.id}:accounts"
    payload = body.model_dump()
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    if db.scalar(
        select(Account.id).where(
            Account.provider_id == body.provider_id, Account.label == body.label
        )
    ):
        raise DomainError("CONFIG_CONFLICT", 409, "账号标签已存在")
    row = Account(**payload, created_at=int(time.time()))
    db.add(row)
    db.flush()
    data = account_data(row)
    remember(db, scope, key, payload, data, 201)
    audit(db, actor.id, "ACCOUNT_CREATED", row.id)
    return result(request, data)


@router.get("/credentials", response_model=Envelope[list[CredentialView]])
def list_credentials(
    request: Request, db: DB, actor: Actor, limit: ApiPageLimit, cursor: ResourceCursor = None
):
    rows, next_cursor = resource_page(
        db, Credential, (Credential.account_id, Credential.priority, Credential.id), limit, cursor
    )
    return result(request, [credential_data(row) for row in rows], next_cursor=next_cursor)


def store_secret(db, vault, account_id, secret, priority, existing=None):
    if db.get(Account, account_id) is None:
        raise DomainError("NOT_FOUND", 404, "账号不存在")
    identity = existing.id if existing else None
    if identity is None:
        from l10n_platform.storage.models import new_id

        identity = new_id()
    vault_secret_id = vault.put(db, "translation", identity, {"api_key": secret})
    fingerprint = hashlib.sha256(secret.encode()).hexdigest()[:8]
    if existing:
        vault.revoke(db, existing.vault_secret_id)
        existing.vault_secret_id = vault_secret_id
        existing.priority = priority
        existing.enabled = True
        existing.revoked_at = None
        existing.fingerprint = fingerprint
        return existing
    row = Credential(
        id=identity,
        account_id=account_id,
        priority=priority,
        vault_secret_id=vault_secret_id,
        fingerprint=fingerprint,
        created_at=int(time.time()),
    )
    db.add(row)
    return row


@router.post("/credentials", status_code=201, response_model=Envelope[CredentialView])
def create_credential(body: CredentialInput, request: Request, db: DB, actor: Actor):
    vault = request.app.state.vault
    key = request.headers.get("Idempotency-Key")
    scope = f"{actor.id}:credentials"
    payload = {
        "account_id": body.account_id,
        "priority": body.priority,
        "secret_digest": hashlib.sha256(body.secret.get_secret_value().encode()).hexdigest(),
    }
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    row = store_secret(db, vault, body.account_id, body.secret.get_secret_value(), body.priority)
    db.flush()
    data = credential_data(row)
    remember(db, scope, key, payload, data, 201)
    audit(db, actor.id, "CREDENTIAL_CREATED", row.id)
    return result(request, data)


@router.post("/credentials/{identity}/rotate", response_model=Envelope[CredentialView])
def rotate_credential(identity: str, body: CredentialInput, request: Request, db: DB, actor: Actor):
    row = db.get(Credential, identity)
    if not row or row.revoked_at is not None:
        raise DomainError("NOT_FOUND", 404, "凭据不存在")
    if body.account_id != row.account_id:
        raise DomainError("CONFIG_INVALID", 422, "轮换不能更换所属账号")
    store_secret(
        db,
        request.app.state.vault,
        body.account_id,
        body.secret.get_secret_value(),
        body.priority,
        existing=row,
    )
    audit(db, actor.id, "CREDENTIAL_ROTATED", row.id)
    return result(request, credential_data(row))


@router.delete("/credentials/{identity}", status_code=204)
def revoke_credential(identity: str, request: Request, db: DB, actor: Actor):
    row = db.get(Credential, identity)
    if not row:
        raise DomainError("NOT_FOUND", 404, "凭据不存在")
    row.enabled, row.revoked_at = False, int(time.time())
    request.app.state.vault.revoke(db, row.vault_secret_id)
    audit(db, actor.id, "CREDENTIAL_REVOKED", row.id)


@router.get("/resource-pools", response_model=Envelope[list[ResourcePoolView]])
def list_pools(
    request: Request, db: DB, actor: Actor, limit: ApiPageLimit, cursor: ResourceCursor = None
):
    rows, next_cursor = resource_page(
        db, ResourcePool, (ResourcePool.name, ResourcePool.id), limit, cursor
    )
    return result(request, [pool_data(db, row) for row in rows], next_cursor=next_cursor)


@router.post("/resource-pools", status_code=201, response_model=Envelope[ResourcePoolView])
def create_pool(body: ResourcePoolInput, request: Request, db: DB, actor: Actor):
    if body.project_id and db.get(Project, body.project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    check_routes(db, body.routes)
    key, scope = request.headers.get("Idempotency-Key"), f"{actor.id}:pools"
    payload = body.model_dump()
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    row = ResourcePool(
        project_id=body.project_id, name=body.name, head_revision=1, created_at=int(time.time())
    )
    db.add(row)
    db.flush()
    db.add(
        ResourcePoolRevision(
            pool_id=row.id,
            revision=1,
            routes_json=[route.model_dump() for route in body.routes],
            created_at=int(time.time()),
        )
    )
    db.flush()
    data = pool_data(db, row)
    remember(db, scope, key, payload, data, 201)
    audit(db, actor.id, "RESOURCE_POOL_CREATED", row.id)
    return result(request, data)


@router.post(
    "/resource-pools/{identity}/revisions",
    status_code=201,
    response_model=Envelope[ResourcePoolView],
)
def revise_pool(
    identity: str,
    body: ResourcePoolRevisionInput,
    request: Request,
    db: DB,
    actor: Actor,
    expected: Expected,
):
    row = db.get(ResourcePool, identity)
    if not row:
        raise DomainError("NOT_FOUND", 404, "资源池不存在")
    key = request.headers.get("Idempotency-Key")
    scope = f"{actor.id}:pool-revision:{identity}"
    payload = {"body": body.model_dump(), "expected": expected}
    cached = replay(db, scope, key, payload)
    if cached:
        return result(request, cached)
    if row.head_revision != expected:
        raise DomainError("PRECONDITION_FAILED", 412, "资源池已更新，请重新加载")
    check_routes(db, body.routes)
    row.name, row.head_revision = body.name, row.head_revision + 1
    db.add(
        ResourcePoolRevision(
            pool_id=row.id,
            revision=row.head_revision,
            routes_json=[route.model_dump() for route in body.routes],
            created_at=int(time.time()),
        )
    )
    audit(db, actor.id, "RESOURCE_POOL_REVISED", row.id)
    data = pool_data(db, row)
    remember(db, scope, key, payload, data, 201)
    return result(request, data)


@router.get("/resource-health", response_model=Envelope[list[HealthView]])
def resource_health(
    request: Request, db: DB, actor: Actor, limit: ApiPageLimit, cursor: ResourceCursor = None
):
    rows, next_cursor = resource_page(
        db,
        ResourceHealth,
        (ResourceHealth.updated_at, ResourceHealth.resource_key),
        limit,
        cursor,
        descending=True,
    )
    return result(
        request,
        [
            {
                "resource_key": row.resource_key,
                "scope_type": row.scope_type,
                "scope_id": row.scope_id,
                "state": row.state,
                "cooldown_until": row.cooldown_until,
                "reason": row.reason,
                "updated_at": row.updated_at,
            }
            for row in rows
        ],
        next_cursor=next_cursor,
    )
