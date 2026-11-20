import fcntl
import os
import shutil
import uuid
import zipfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

from l10n_platform.domain.errors import DomainError

MAX_FILES = 10000
MAX_UNCOMPRESSED = 1024 * 1024 * 1024


def _safe_name(name: str) -> bool:
    return (
        bool(name)
        and not name.startswith("/")
        and "\\" not in name
        and ".." not in Path(name).parts
        and "\x00" not in name
    )


def extract_archive(source, destination: Path):
    try:
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_FILES:
                raise DomainError("DEPLOY_INVALID", 409, "构建包文件数量超限")
            total = 0
            for info in infos:
                if not _safe_name(info.filename):
                    raise DomainError("DEPLOY_INVALID", 409, "构建包包含越界路径")
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise DomainError("DEPLOY_INVALID", 409, "构建包包含符号链接")
                total += info.file_size
                if total > MAX_UNCOMPRESSED:
                    raise DomainError("DEPLOY_INVALID", 409, "构建包解压大小超限")
                target = (destination / info.filename).resolve()
                if not target.is_relative_to(destination.resolve()):
                    raise DomainError("DEPLOY_INVALID", 409, "构建包路径越界")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
    except (zipfile.BadZipFile, OSError, RuntimeError):
        raise DomainError("DEPLOY_INVALID", 409, "构建包无法解压") from None


@contextmanager
def project_lock(target: Path):
    """Serialize pointer switch, health check, rollback and receipt reads per project."""
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(target / ".deploy.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


class WebAtomicDeployer:
    """Atomic current-pointer switch under a configured local target; no remote commands."""

    def __init__(self, root: Path):
        self.root = root
        self.health_hook = None

    def current_ref(self, project_id: str):
        target = (self.root / project_id).resolve()
        current = target / "current"
        return os.readlink(current) if current.is_symlink() else None

    def deploy(
        self,
        project_id: str,
        artifact,
        source,
        entry: str = "index.html",
        *,
        switch_authority=nullcontext,
    ):
        if not _safe_name(entry):
            raise DomainError("CONFIG_INVALID", 422, "部署入口路径无效")
        target = (self.root / project_id).resolve()
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        versions = target / "versions"
        versions.mkdir(exist_ok=True, mode=0o700)
        version = versions / artifact.sha256
        if not version.exists():
            temporary = versions / f".{artifact.sha256[:16]}.{uuid.uuid4().hex}.tmp"
            temporary.mkdir()
            try:
                extract_archive(source, temporary)
                page = temporary / entry
                if not page.is_file() or page.stat().st_size == 0:
                    raise DomainError("DEPLOY_INVALID", 409, "构建包缺少部署入口")
                try:
                    os.rename(temporary, version)
                except OSError:
                    # A parallel deploy of the same verified digest may have won the rename.
                    if not version.is_dir():
                        raise
                    shutil.rmtree(temporary)
            except BaseException:
                shutil.rmtree(temporary, ignore_errors=True)
                raise
        with project_lock(target), switch_authority():
            current = target / "current"
            previous = os.readlink(current) if current.is_symlink() else None
            link = target / f".current.{uuid.uuid4().hex}"
            os.symlink(os.path.relpath(version, target), link)
            os.replace(link, current)
            try:
                if self.health_hook:
                    self.health_hook(artifact)
                page = current / entry
                healthy = page.is_file() and page.stat().st_size > 0
            except Exception:
                # Any post-switch health failure (I/O, permissions, hook) must roll back.
                healthy = False
            if not healthy:
                if previous:
                    rollback = target / f".rollback.{uuid.uuid4().hex}"
                    os.symlink(previous, rollback)
                    os.replace(rollback, current)
                else:
                    current.unlink(missing_ok=True)
                error = DomainError("DEPLOY_FAILED", 503, "部署入口健康检查失败，已回退")
                error.deploy_state = {
                    "previous": previous,
                    "current": os.readlink(current) if current.is_symlink() else None,
                }
                raise error
            return {"previous": previous, "current": os.readlink(current)}
