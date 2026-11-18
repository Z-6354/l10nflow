import hashlib
import os
import time
from pathlib import Path

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact

MAX_ARTIFACT = 2 * 1024 * 1024 * 1024


class ArtifactStore:
    def __init__(self, root: Path):
        self.root = root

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
        digest = hashlib.sha256(data).hexdigest()
        target = self._path(digest)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise DomainError("ARTIFACT_MISMATCH", 409, "内容寻址缓存损坏")
        else:
            temporary = target.with_name(f".{digest}.{os.getpid()}.tmp")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, target)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        row = Artifact(
            project_id=project_id,
            release_id=release_id,
            kind=kind,
            stage=stage,
            sha256=digest,
            size=len(data),
            storage_ref=f"sha256/{digest}",
            visibility=visibility,
            candidate_sha=candidate_sha,
            created_at=int(time.time()),
        )
        db.add(row)
        db.flush()
        return row

    def path_for(self, artifact):
        return self._path(artifact.sha256)

    def read(self, artifact):
        path = self._path(artifact.sha256)
        try:
            data = path.read_bytes()
        except OSError:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None
        if hashlib.sha256(data).hexdigest() != artifact.sha256:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品摘要不一致")
        return data

    def size(self, artifact):
        try:
            return self._path(artifact.sha256).stat().st_size
        except OSError:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None
