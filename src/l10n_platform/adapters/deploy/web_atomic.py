import fcntl
import os
import re
import shutil
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


def _safe_name(name: str) -> bool:
    return (
        bool(name)
        and not name.startswith("/")
        and "\\" not in name
        and ".." not in Path(name).parts
        and "\x00" not in name
    )


def extract_archive(source, destination: Path, *, settings: Settings):
    try:
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if len(infos) > settings.deploy_max_files:
                raise DomainError("DEPLOY_INVALID", 409, "构建包文件数量超限")
            total = 0
            for info in infos:
                if not _safe_name(info.filename):
                    raise DomainError("DEPLOY_INVALID", 409, "构建包包含越界路径")
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise DomainError("DEPLOY_INVALID", 409, "构建包包含符号链接")
                total += info.file_size
                if total > settings.deploy_max_uncompressed_bytes:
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

    def __init__(self, root: Path, *, settings: Settings | None = None):
        self.settings = settings or Settings()
        self.root = root
        self.health_hook = None

    def current_ref(self, project_id: str):
        target = (self.root / project_id).resolve()
        current = target / "current"
        return os.readlink(current) if current.is_symlink() else None

    def lock(self, project_id: str):
        return project_lock((self.root / project_id).resolve())

    def prepare(self, project_id: str, artifact, source, entry: str) -> str:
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
                extract_archive(source, temporary, settings=self.settings)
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
        return os.path.relpath(version, target)

    def prune_versions(self, project_id: str, keep: int, pending: set[str]):
        """Trim extracted versions after a healthy switch, under the project lock."""
        if keep <= 0:
            return
        versions = self.root / project_id / "versions"
        current = self.current_ref(project_id)
        directories = [
            path
            for path in versions.iterdir()
            if re.fullmatch(r"[0-9a-f]{64}", path.name) and not path.is_symlink() and path.is_dir()
        ]
        directories.sort(
            key=lambda path: (
                f"versions/{path.name}" == current,
                path.stat().st_mtime_ns,
                path.name,
            ),
            reverse=True,
        )
        for path in directories[keep:]:
            if path.name not in pending:
                shutil.rmtree(path)

    def switch_ref(self, project_id: str, ref: str | None):
        """Replace the live pointer while the caller holds the project lock."""
        target = (self.root / project_id).resolve()
        current = target / "current"
        if ref is None:
            current.unlink(missing_ok=True)
            return
        link = target / f".current.{uuid.uuid4().hex}"
        os.symlink(ref, link)
        try:
            os.replace(link, current)
        finally:
            link.unlink(missing_ok=True)

    def healthy(self, project_id: str, artifact, entry: str) -> bool:
        try:
            if self.health_hook:
                self.health_hook(artifact)
            page = self.root / project_id / "current" / entry
            return page.is_file() and page.stat().st_size > 0
        except Exception:
            return False
