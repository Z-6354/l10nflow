from dataclasses import dataclass

from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    Account,
    Credential,
    ModelSpec,
    Provider,
    ResourcePool,
    ResourcePoolRevision,
)
from l10n_platform.translation import health


@dataclass(frozen=True)
class Candidate:
    route_priority: int
    model: ModelSpec
    provider: Provider
    account: Account
    credential: Credential

    @property
    def health_keys(self):
        return (
            health.credential_key(self.credential.id),
            health.quota_key(self.account.quota_group),
            health.provider_key(self.provider.id),
        )


def pool_revision(db, pool_id, revision=None):
    pool = db.get(ResourcePool, pool_id)
    if pool is None:
        raise DomainError("NOT_FOUND", 404, "资源池不存在")
    row = db.scalar(
        select(ResourcePoolRevision).where(
            ResourcePoolRevision.pool_id == pool_id,
            ResourcePoolRevision.revision == (revision or pool.head_revision),
        )
    )
    if row is None:
        raise DomainError("CONFIG_INVALID", 422, "资源池修订不存在")
    return pool, row


def candidates(db, pool_id, revision=None):
    _, row = pool_revision(db, pool_id, revision)
    now = None
    result = []
    for route in sorted(row.routes_json, key=lambda item: item["priority"]):
        model = db.get(ModelSpec, route["model_ref"])
        if model is None:
            raise DomainError("CONFIG_INVALID", 422, "资源池引用的模型不存在")
        provider = db.get(Provider, model.provider_id)
        for account_ref in route["account_refs"]:
            account = db.get(Account, account_ref)
            if account is None or account.provider_id != provider.id or account.status != "ACTIVE":
                continue
            credentials = db.scalars(
                select(Credential)
                .where(
                    Credential.account_id == account.id,
                    Credential.enabled.is_(True),
                    Credential.revoked_at.is_(None),
                )
                .order_by(Credential.priority)
            )
            for credential in credentials:
                if health.available(
                    db,
                    (
                        health.credential_key(credential.id),
                        health.quota_key(account.quota_group),
                        health.provider_key(provider.id),
                    ),
                    now,
                ):
                    result.append(
                        Candidate(route["priority"], model, provider, account, credential)
                    )
    return result
