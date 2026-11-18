import time

from l10n_platform.storage.models import ResourceHealth
from l10n_platform.storage.transactions import write_transaction


def credential_key(identity):
    return f"credential:{identity}"


def quota_key(group):
    return f"quota:{group}"


def provider_key(identity):
    return f"provider:{identity}"


def available(db, keys, now=None):
    now = now or int(time.time())
    for key in keys:
        row = db.get(ResourceHealth, key)
        if row and row.cooldown_until > now:
            return False
    return True


def record_failure(sessions, key, scope_type, scope_id, state, reason, cooldown_until):
    with write_transaction(sessions) as db:
        row = db.get(ResourceHealth, key)
        if row is None:
            row = ResourceHealth(
                resource_key=key,
                scope_type=scope_type,
                scope_id=scope_id,
                state=state,
                cooldown_until=cooldown_until,
                reason=reason,
                updated_at=int(time.time()),
            )
            db.add(row)
        else:
            row.state, row.cooldown_until, row.reason = state, cooldown_until, reason
            row.updated_at = int(time.time())


def record_success(sessions, keys):
    with write_transaction(sessions) as db:
        for key in keys:
            row = db.get(ResourceHealth, key)
            if row and row.state != "HEALTHY":
                row.state, row.cooldown_until, row.reason = "HEALTHY", 0, None
                row.updated_at = int(time.time())


def mark(db, key, scope_type, scope_id, state, reason, cooldown_until):
    row = db.get(ResourceHealth, key)
    if row is None:
        db.add(
            ResourceHealth(
                resource_key=key,
                scope_type=scope_type,
                scope_id=scope_id,
                state=state,
                cooldown_until=cooldown_until,
                reason=reason,
                updated_at=int(time.time()),
            )
        )
    else:
        row.state, row.cooldown_until, row.reason = state, cooldown_until, reason
        row.updated_at = int(time.time())


def clear(db, keys, now=None):
    now = now or int(time.time())
    for key in keys:
        row = db.get(ResourceHealth, key)
        if row and row.state != "HEALTHY" and row.cooldown_until <= now:
            row.state, row.cooldown_until, row.reason = "HEALTHY", 0, None
            row.updated_at = now
