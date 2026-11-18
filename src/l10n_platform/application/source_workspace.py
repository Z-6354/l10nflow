"""Materialize the locked source commit from the local mirror for extraction.

Extraction runs against a read-only working copy, never against the mirror itself.
The copy is addressed by commit SHA, so a rerun of the same run step reuses it.
"""

import json
import os
import re
import shutil
import subprocess
import tarfile
import uuid
from pathlib import Path

from l10n_platform.domain.errors import DomainError

SHA = re.compile(r"^[0-9a-f]{40}$")
MIRROR_NAME = re.compile(r"^[0-9a-f-]{36}-\d+-\d+\.git$")
IDENTITY = re.compile(r"^[0-9a-f-]{36}$")
MAX_FILES = 200_000
MAX_BYTES = 2 * 1024 * 1024 * 1024


def _environment():
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https",
    }


def _git(arguments, *, timeout):
    try:
        result = subprocess.run(
            ["git", *arguments],
            capture_output=True,
            timeout=timeout,
            env=_environment(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用") from None
    if result.returncode:
        raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用")
    return result.stdout


def _contains(mirror: Path, sha: str) -> bool:
    try:
        result = subprocess.run(
            ["git", "--git-dir", str(mirror), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            timeout=30,
            env=_environment(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def find_mirror(root: Path, project_id: str, heads: set[str]) -> tuple[Path, str]:
    """Return the newest mirror whose HEAD is one of the locked source commits."""
    if not IDENTITY.fullmatch(project_id) or not heads or any(not SHA.fullmatch(h) for h in heads):
        raise DomainError("SOURCE_INVALID", 409, "来源锁缺少有效的默认分支提交")
    base = root.resolve()
    parent = (base / project_id / "mirrors").resolve()
    if not parent.is_relative_to(base) or not parent.is_dir():
        raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用")
    candidates = [
        row
        for row in parent.iterdir()
        if MIRROR_NAME.fullmatch(row.name)
        and row.is_dir()
        and not row.is_symlink()
        and row.resolve().is_relative_to(base)
    ]
    candidates.sort(key=lambda row: row.stat().st_mtime, reverse=True)
    for mirror in candidates:
        if not any(_contains(mirror, head) for head in heads):
            continue
        try:
            head = (
                _git(["--git-dir", str(mirror), "rev-parse", "HEAD"], timeout=30).decode().strip()
            )
        except DomainError:
            continue
        if head in heads:
            return mirror, head
    raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用")


def _validate(archive: tarfile.TarFile):
    total = 0
    members = archive.getmembers()
    if len(members) > MAX_FILES:
        raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码文件数量超过提取范围")
    for member in members:
        name = member.name
        parts = Path(name).parts
        if (
            not name
            or name.startswith("/")
            or "\\" in name
            or "\x00" in name
            or ".." in parts
            or member.issym()
            or member.islnk()
            or member.isdev()
        ):
            raise DomainError("SOURCE_INVALID", 409, "源码归档包含不允许的路径或链接")
        if member.isfile():
            total += member.size
            if total > MAX_BYTES:
                raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码解包大小超过提取范围")


def materialize(mirror: Path, head: str, sources: Path, *, timeout: int = 120) -> Path:
    """Extract the locked commit into an immutable, content-addressed directory."""
    if not SHA.fullmatch(head):
        raise DomainError("SOURCE_INVALID", 409, "来源 HEAD 无效")
    sources.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = sources / head[:16]
    marker = sources / f"{head[:16]}.json"
    if target.is_dir() and marker.is_file():
        try:
            recorded = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            recorded = {}
        if recorded.get("head") == head:
            return target
    archive_path = sources / f".{head[:16]}-{uuid.uuid4().hex}.tar"
    temporary = sources / f".{head[:16]}-{uuid.uuid4().hex}.tmp"
    temporary.mkdir(mode=0o700)
    try:
        _git(
            [
                "--git-dir",
                str(mirror),
                "archive",
                "--format=tar",
                "-o",
                str(archive_path),
                head,
            ],
            timeout=timeout,
        )
        try:
            with tarfile.open(archive_path, mode="r:") as archive:
                _validate(archive)
                archive.extractall(temporary, filter="data")
        except (tarfile.TarError, OSError):
            raise DomainError("SOURCE_INVALID", 409, "源码归档无法解包") from None
        marker_tmp = sources / f".{head[:16]}-{uuid.uuid4().hex}.json.tmp"
        marker_tmp.write_text(json.dumps({"head": head}), encoding="utf-8")
        try:
            os.replace(temporary, target)
        except OSError:
            marker_tmp.unlink(missing_ok=True)
            if target.is_dir() and marker.is_file():
                try:
                    recorded = json.loads(marker.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    recorded = {}
                if recorded.get("head") == head:
                    return target
            raise DomainError("SOURCE_CONFLICT", 409, "源码工作区已被其他进程占用") from None
        os.replace(marker_tmp, marker)
        return target
    finally:
        archive_path.unlink(missing_ok=True)
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
