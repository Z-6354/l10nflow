import time

from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import IdempotencyRecord


def replay(db, scope, key, payload):
    if not key:
        return None
    if len(key) > 128 or not key.isascii() or not key.isprintable():
        raise DomainError("CONFIG_INVALID", 422, "幂等键格式无效")
    row = db.get(IdempotencyRecord, (scope, key))
    if row and row.request_digest != digest(payload):
        raise DomainError("IDEMPOTENCY_CONFLICT", 409, "相同幂等键不能提交不同内容")
    return row.response_json if row else None


def remember(db, scope, key, payload, response, status):
    if key:
        db.add(
            IdempotencyRecord(
                scope=scope,
                key=key,
                request_digest=digest(payload),
                response_json=response,
                status=status,
                created_at=int(time.time()),
            )
        )
