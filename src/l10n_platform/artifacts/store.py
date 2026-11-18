import hashlib
import io
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact

MAX_ARTIFACT = 2 * 1024 * 1024 * 1024
CHUNK = 1024 * 1024


def _open_blob(path: Path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None
    return os.fdopen(descriptor, "rb")


def _digest_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with _open_blob(path) as handle:
        while chunk := handle.read(CHUNK):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


class ArtifactStore:
    def __init__(self, root: Path, min_free_bytes: int = 0):
        self.root = root
        self.min_free_bytes = min_free_bytes
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise DomainError("STORAGE_INVALID", 409, "制品根目录包含不允许的链接") from None
        os.close(descriptor)

    def _path(self, digest):
        return self.root / "sha256" / digest

    def put(
        self,
        db,
        project_id,
        data: bytes,
        kind,
        *,
        visibility="private",
        release_id=None,
        stage="final",
        candidate_sha=None,
    ):
        if not data or len(data) > MAX_ARTIFACT:
            raise DomainError("ARTIFACT_INVALID", 422, "制品大小无效")
        return self.put_stream(
            db,
            project_id,
            io.BytesIO(data),
            kind,
            visibility=visibility,
            release_id=release_id,
            stage=stage,
            candidate_sha=candidate_sha,
        )

    def put_stream(
        self,
        db,
        project_id,
        source,
        kind,
        *,
        visibility="private",
        release_id=None,
        stage="final",
        candidate_sha=None,
    ):
        """Stream a file-like object to content-addressed storage without loading it."""
        if self.min_free_bytes:
            try:
                free = shutil.disk_usage(self.root).free
            except OSError:
                raise DomainError(
                    "STORAGE_UNAVAILABLE", 503, "制品存储不可用", retryable=True
                ) from None
            if free < self.min_free_bytes:
                raise DomainError(
                    "STORAGE_UNAVAILABLE", 503, "制品存储空间低于安全水位", retryable=True
                )
        if self.root.is_symlink():
            raise DomainError("STORAGE_INVALID", 409, "制品目录包含不允许的链接")
        staging = self.root / ".staging"
        if staging.is_symlink():
            raise DomainError("STORAGE_INVALID", 409, "制品暂存目录包含不允许的链接")
        staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = staging / f"{uuid.uuid4().hex}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(descriptor, "wb") as handle:
                while chunk := source.read(CHUNK):
                    size += len(chunk)
                    if size > MAX_ARTIFACT:
                        raise DomainError("ARTIFACT_INVALID", 422, "制品大小无效")
                    digest.update(chunk)
                    handle.write(chunk)
                if size == 0:
                    raise DomainError("ARTIFACT_INVALID", 422, "制品大小无效")
                handle.flush()
                os.fsync(handle.fileno())
            hexdigest = digest.hexdigest()
            target = self._path(hexdigest)
            if target.parent.is_symlink():
                raise DomainError("STORAGE_INVALID", 409, "制品目录包含不允许的链接")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if target.exists():
                try:
                    existing = _digest_file(target)
                except OSError:
                    raise DomainError("ARTIFACT_MISMATCH", 409, "内容寻址缓存损坏") from None
                if existing != (size, hexdigest):
                    raise DomainError("ARTIFACT_MISMATCH", 409, "内容寻址缓存损坏")
                temporary.unlink(missing_ok=True)
            else:
                os.replace(temporary, target)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return self.record(
            db,
            project_id,
            hexdigest,
            size,
            kind,
            visibility=visibility,
            release_id=release_id,
            stage=stage,
            candidate_sha=candidate_sha,
        )

    def record(
        self,
        db,
        project_id,
        sha256,
        size,
        kind,
        *,
        visibility="private",
        release_id=None,
        stage="final",
        candidate_sha=None,
    ):
        """Register an existing, already verified blob without copying it."""
        if not re.fullmatch(r"[0-9a-f]{64}", sha256) or size < 0:
            raise DomainError("ARTIFACT_INVALID", 422, "制品标识无效")
        row = Artifact(
            project_id=project_id,
            release_id=release_id,
            kind=kind,
            stage=stage,
            sha256=sha256,
            size=size,
            storage_ref=f"sha256/{sha256}",
            visibility=visibility,
            candidate_sha=candidate_sha,
            created_at=int(time.time()),
        )
        db.add(row)
        db.flush()
        return row

    def path_for(self, artifact):
        return self._path(artifact.sha256)

    def open_verified(self, artifact):
        """Open once, verify the full digest with bounded memory, then rewind."""
        path = self._path(artifact.sha256)
        handle = _open_blob(path)
        try:
            digest = hashlib.sha256()
            size = 0
            while chunk := handle.read(CHUNK):
                size += len(chunk)
                digest.update(chunk)
            if size != artifact.size or digest.hexdigest() != artifact.sha256:
                raise DomainError("ARTIFACT_MISMATCH", 409, "制品摘要不一致")
            handle.seek(0)
            return handle
        except BaseException:
            handle.close()
            raise

    def verify(self, artifact) -> Path:
        """Verify size and SHA256 by streaming the stored file."""
        with self.open_verified(artifact):
            pass
        return self._path(artifact.sha256)

    def read(self, artifact):
        path = self.verify(artifact)
        try:
            return path.read_bytes()
        except OSError:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None

    def size(self, artifact):
        try:
            return self._path(artifact.sha256).stat().st_size
        except OSError:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None

    def digests(self, artifact):
        """Return (size, sha256, sha512) for feed generation in one streaming pass."""
        path = self._path(artifact.sha256)
        sha256 = hashlib.sha256()
        sha512 = hashlib.sha512()
        size = 0
        try:
            with _open_blob(path) as handle:
                while chunk := handle.read(CHUNK):
                    size += len(chunk)
                    sha256.update(chunk)
                    sha512.update(chunk)
        except OSError:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None
        hexdigest = sha256.hexdigest()
        if size != artifact.size or hexdigest != artifact.sha256:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品摘要不一致")
        return size, hexdigest, sha512.digest()
