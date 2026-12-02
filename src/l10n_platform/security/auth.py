import hashlib
import secrets
import time
from dataclasses import dataclass
from functools import lru_cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    Admin,
    AuditEvent,
    LoginThrottle,
    SessionRecord,
    SystemState,
)


@lru_cache(maxsize=8)
def _password_policy(time_cost: int, memory_cost: int, parallelism: int):
    passwords = PasswordHasher(
        time_cost=time_cost, memory_cost=memory_cost, parallelism=parallelism
    )
    return passwords, passwords.hash(secrets.token_urlsafe(32))


def password_policy(settings):
    return _password_policy(
        settings.argon2_time_cost, settings.argon2_memory_cost, settings.argon2_parallelism
    )


def hash_token(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def audit(db, actor, event, target, project_id=None, details=None):
    db.add(
        AuditEvent(
            actor=actor,
            event=event,
            target=target,
            project_id=project_id,
            redacted_json=details or {},
            time=int(time.time()),
        )
    )


@dataclass(frozen=True)
class Identity:
    id: str
    login: str
    session_hash: str


def initialize(db, login: str, password: str, *, settings):
    changed = db.execute(
        update(SystemState)
        .where(SystemState.id == 1, SystemState.initialized.is_(False))
        .values(initialized=True)
    ).rowcount
    if not changed:
        raise DomainError("ALREADY_INITIALIZED", 409, "系统已经初始化")
    passwords, _ = password_policy(settings)
    admin = Admin(login=login, password_hash=passwords.hash(password))
    db.add(admin)
    db.flush()
    audit(db, admin.id, "SETUP_COMPLETED", admin.id)
    return admin


def authenticate(db, login: str, password: str, client: str, *, settings):
    now = int(time.time())
    # Persistent per-client and global windows limit login storms across restarts and names.
    for scope, limit in (
        (hash_token(client), settings.login_client_max_attempts),
        ("global", settings.login_global_max_attempts),
    ):
        db.execute(
            insert(LoginThrottle)
            .values(scope=scope, attempts=0, window_start=now)
            .on_conflict_do_nothing()
        )
        throttle = db.get(LoginThrottle, scope)
        if now - throttle.window_start >= settings.login_throttle_window_seconds:
            throttle.attempts, throttle.window_start = 0, now
        if throttle.attempts >= limit:
            db.commit()
            raise DomainError("RATE_LIMITED", 429, "登录尝试过多，请稍后重试", retryable=True)
        throttle.attempts += 1
    db.flush()
    admin = db.scalar(select(Admin).where(Admin.login == login))
    passwords, dummy_hash = password_policy(settings)
    try:
        passwords.verify(admin.password_hash if admin else dummy_hash, password)
        valid = admin is not None and admin.disabled_at is None
    except (VerificationError, InvalidHashError):
        valid = False
    if not valid:
        audit(db, "anonymous", "LOGIN_FAILED", "session")
        db.commit()  # Failed attempts must survive the error response.
        raise DomainError("UNAUTHENTICATED", 401, "用户名或密码不正确")
    if passwords.check_needs_rehash(admin.password_hash):
        admin.password_hash = passwords.hash(password)
    return admin


def create_session(db, admin, ttl):
    token = secrets.token_urlsafe(32)
    csrf = hash_token(token + ":csrf")
    db.add(
        SessionRecord(
            id_hash=hash_token(token),
            admin_id=admin.id,
            csrf_hash=hash_token(csrf),
            expires_at=int(time.time()) + ttl,
        )
    )
    audit(db, admin.id, "SESSION_CREATED", "session")
    return token, csrf


def identify(db, token: str | None, csrf: str | None, write: bool) -> Identity:
    if not token:
        raise DomainError("UNAUTHENTICATED", 401, "请先登录")
    record = db.get(SessionRecord, hash_token(token))
    now = int(time.time())
    if not record or record.revoked_at or record.expires_at <= now:
        raise DomainError("UNAUTHENTICATED", 401, "会话已失效，请重新登录")
    admin = db.get(Admin, record.admin_id)
    if not admin or admin.disabled_at:
        raise DomainError("UNAUTHENTICATED", 401, "管理员已停用")
    if write and (not csrf or not secrets.compare_digest(record.csrf_hash, hash_token(csrf))):
        raise DomainError("CSRF_INVALID", 403, "安全校验失效，请重新登录")
    return Identity(admin.id, admin.login, record.id_hash)
