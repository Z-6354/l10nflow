import base64
import json
import os
import stat
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from l10n_platform.domain.config import canonical_json
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import VaultSecret, new_id


class SecretVault:
    """Authenticated encryption with purpose/target/revision-bound access."""

    def __init__(self, key_file: Path):
        self.key_file = key_file

    @staticmethod
    def initialize(path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(AESGCM.generate_key(bit_length=256))
            handle.flush()
            os.fsync(handle.fileno())

    def key(self) -> bytes:
        try:
            fd = os.open(self.key_file, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_mode & 0o077
                    or info.st_uid != os.getuid()
                ):
                    raise ValueError("unsafe key permissions")
                key = handle.read(33)
            if len(key) != 32:
                raise ValueError("invalid key")
            return key
        except (OSError, ValueError):
            raise DomainError(
                "SECRETS_UNAVAILABLE", 503, "请先配置独立的 0600 主密钥文件"
            ) from None

    def ready(self) -> bool:
        try:
            self.key()
            return True
        except DomainError:
            return False

    def put(self, db, purpose: str, target: str, value: dict) -> str:
        identity = new_id()
        aad = canonical_json([identity, purpose, target, 1]).encode()
        nonce = os.urandom(12)
        encrypted = AESGCM(self.key()).encrypt(nonce, canonical_json(value).encode(), aad)
        db.add(
            VaultSecret(
                id=identity,
                purpose=purpose,
                target=target,
                revision=1,
                ciphertext=base64.b64encode(nonce + encrypted).decode(),
            )
        )
        db.flush()
        return identity

    def resolve(self, db, identity: str, *, purpose: str, target: str) -> dict:
        row = db.get(VaultSecret, identity, populate_existing=True)
        if not row or row.revoked_at is not None or row.purpose != purpose or row.target != target:
            raise DomainError("CREDENTIAL_REVOKED", 409, "凭据已撤销或用途不匹配")
        try:
            blob = base64.b64decode(row.ciphertext, validate=True)
            aad = canonical_json([row.id, purpose, target, row.revision]).encode()
            return json.loads(AESGCM(self.key()).decrypt(blob[:12], blob[12:], aad))
        except (InvalidTag, ValueError, KeyError):
            raise DomainError("SECRETS_UNAVAILABLE", 503, "凭据完整性校验失败") from None

    def revoke(self, db, identity: str):
        row = db.get(VaultSecret, identity)
        if row and row.revoked_at is None:
            row.revoked_at = int(time.time())
