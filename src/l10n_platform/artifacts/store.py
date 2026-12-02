import hashlib
import io
import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.storage.models import Artifact


def _open_blob(path: Path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None
    return os.fdopen(descriptor, "rb")


def _digest_file(path: Path, chunk_bytes: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with _open_blob(path) as handle:
        while chunk := handle.read(chunk_bytes):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


class ArtifactStore:
    def __init__(self, root: Path, min_free_bytes: int = 0, *, settings: Settings | None = None):
        self.settings = settings or Settings()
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
        if not data or len(data) > self.settings.artifact_max_bytes:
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
        expected=None,
    ):
        """Stream a file-like object to content-addressed storage without loading it."""
        maximum = self._stream_limit(expected)
        self._check_space()
        staging = self.root / ".staging"
        if staging.is_symlink():
            raise DomainError("STORAGE_INVALID", 409, "制品暂存目录包含不允许的链接")
        staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = staging / f"{uuid.uuid4().hex}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                size, hexdigest = self._copy_verified(source, handle, expected, maximum)
            target = self._path(hexdigest)
            if target.parent.is_symlink():
                raise DomainError("STORAGE_INVALID", 409, "制品目录包含不允许的链接")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if target.exists():
                try:
                    existing = _digest_file(target, self.settings.artifact_chunk_bytes)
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

    def _stream_limit(self, expected):
        if expected is None:
            return self.settings.artifact_max_bytes
        size, sha256 = expected
        if (
            type(size) is not int
            or not 0 < size <= self.settings.artifact_max_bytes
            or not isinstance(sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha256)
        ):
            raise DomainError("ARTIFACT_INVALID", 422, "制品声明大小或摘要无效")
        return size

    def _check_space(self):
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

    def _copy_verified(self, source, handle, expected, maximum):
        def chunks():
            remaining = maximum
            # Read at most one byte past the declared limit to detect overrun.
            while chunk := source.read(min(self.settings.artifact_chunk_bytes, remaining + 1)):
                yield chunk
                remaining -= len(chunk)

        result = ArtifactStore._write_verified(chunks(), handle, expected, maximum)
        handle.flush()
        os.fsync(handle.fileno())
        return result

    @staticmethod
    def _write_verified(chunks, handle, expected, maximum):
        digest = hashlib.sha256()
        size = 0
        for chunk in chunks:
            size += len(chunk)
            if size > maximum:
                code = "ARTIFACT_MISMATCH" if expected else "ARTIFACT_INVALID"
                raise DomainError(code, 409 if expected else 422, "制品超过允许大小")
            digest.update(chunk)
            handle.write(chunk)
        hexdigest = digest.hexdigest()
        if expected is not None and (size, hexdigest) != expected:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品摘要或大小不一致")
        if not size:
            raise DomainError("ARTIFACT_INVALID", 422, "制品大小无效")
        return size, hexdigest

    @contextmanager
    def open_for_publish(self, artifact, *, r2=None):
        """Yield verified, rewindable asset bytes from the recorded storage backend."""
        if artifact.storage_backend not in {"r2", "r2_public"}:
            with self.open_verified(artifact) as handle:
                yield handle
            return
        if r2 is None or not r2.enabled or not artifact.storage_key:
            raise DomainError("STORAGE_UNAVAILABLE", 503, "R2 制品存储不可用", retryable=True)
        expected = (artifact.size, artifact.sha256)
        maximum = self._stream_limit(expected)
        self._check_space()
        with TemporaryFile(dir=self.root) as handle:
            with r2.object_chunks(
                artifact.storage_key, self.settings.artifact_chunk_bytes
            ) as chunks:
                self._write_verified(chunks, handle, expected, maximum)
            handle.seek(0)
            yield handle

    @contextmanager
    def prepare_stream(self, source, expected):
        """Stage a verified stream on the CAS filesystem, outside the SQL writer lock."""
        maximum = self._stream_limit(expected)
        self._check_space()
        # Prune scans .staging and sha256, not these private per-ingestion directories.
        with TemporaryDirectory(prefix=".incoming-", dir=self.root) as directory:
            path = Path(directory) / "verified"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                size, sha256 = self._copy_verified(source, handle, expected, maximum)
            yield path, size, sha256

    def install_prepared(self, db, prepared, project_id, kind, **metadata):
        """Atomically install already-verified bytes and register them under the writer lock."""
        temporary, size, sha256 = prepared
        target = self._path(sha256)
        if target.parent.is_symlink():
            raise DomainError("STORAGE_INVALID", 409, "制品目录包含不允许的链接")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Replacing with verified identical content is safe for readers with the old inode open
        # and avoids hashing an existing large file while holding SQLite's writer lock.
        os.replace(temporary, target)
        return self.record(db, project_id, sha256, size, kind, **metadata)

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
            while chunk := handle.read(self.settings.artifact_chunk_bytes):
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
                while chunk := handle.read(self.settings.artifact_chunk_bytes):
                    size += len(chunk)
                    sha256.update(chunk)
                    sha512.update(chunk)
        except OSError:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None
        hexdigest = sha256.hexdigest()
        if size != artifact.size or hexdigest != artifact.sha256:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品摘要不一致")
        return size, hexdigest, sha512.digest()
