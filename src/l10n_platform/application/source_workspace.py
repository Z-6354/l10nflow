"""Materialize the locked source commit from the local mirror for extraction.

Extraction runs against a read-only working copy, never against the mirror itself.
The copy is addressed by commit SHA, so a rerun of the same run step reuses it.
The caller must pass the exact locked commit; mirror HEAD is never trusted.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import uuid
from pathlib import Path

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

SHA = re.compile(r"^[0-9a-f]{40}$")
MIRROR_NAME = re.compile(r"^[0-9a-f-]{36}-\d+-\d+\.git$")
IDENTITY = re.compile(r"^[0-9a-f-]{36}$")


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


def _archive(
    mirror: Path, head: str, target: Path, *, timeout: int, max_archive_bytes: int, paths=()
):
    """Stream git archive to disk with a hard write cap; never buffer it in memory."""
    try:
        process = subprocess.Popen(
            ["git", "--git-dir", str(mirror), "archive", "--format=tar", head, "--", *paths],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_environment(),
        )
    except OSError:
        raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用") from None
    timer = threading.Timer(timeout, process.kill)
    timer.daemon = True
    timer.start()
    total = 0
    try:
        with open(target, "wb") as handle:
            while True:
                chunk = process.stdout.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_archive_bytes:
                    process.kill()
                    raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码归档超过提取范围")
                handle.write(chunk)
        if process.wait() != 0:
            raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用")
    except DomainError:
        process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
        raise
    finally:
        timer.cancel()
        if process.stdout:
            process.stdout.close()


def _contains(mirror: Path, sha: str, *, timeout: int) -> bool:
    try:
        result = subprocess.run(
            ["git", "--git-dir", str(mirror), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            timeout=timeout,
            env=_environment(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def find_mirror(
    root: Path, project_id: str, head: str, *, settings: Settings | None = None
) -> Path:
    settings = settings if settings is not None else Settings()
    """Return the newest mirror that actually contains the locked commit."""
    if not IDENTITY.fullmatch(project_id) or not SHA.fullmatch(head):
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
        if _contains(mirror, head, timeout=settings.git_probe_timeout_seconds):
            return mirror
    raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用")


def _filter(settings):
    total, count = 0, 0

    def apply(member, path):
        nonlocal total, count
        count += 1
        if count > settings.source_max_files:
            raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码文件数量超过提取范围")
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
            if total > settings.source_max_bytes:
                raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码解包大小超过提取范围")
        return tarfile.data_filter(member, path)

    return apply


def _scope_key(paths) -> str:
    paths = tuple(sorted(set(paths)))
    if not paths:
        return ""
    encoded = json.dumps(list(paths), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def _existing_paths(mirror: Path, head: str, paths, *, timeout: int):
    existing = []
    for path in paths:
        try:
            result = subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(mirror),
                    "ls-tree",
                    "-r",
                    "--name-only",
                    head,
                    "--",
                    path,
                ],
                capture_output=True,
                timeout=timeout,
                env=_environment(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise DomainError("CAPABILITY_MISSING", 409, "本地源码镜像不可用") from None
        if result.returncode == 0 and result.stdout.strip():
            existing.append(path)
    return tuple(existing)


def _marker_ok(target: Path, marker: Path, head: str, paths=()) -> bool:
    if not target.is_dir() or target.is_symlink() or not marker.is_file():
        return False
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    recorded_paths = tuple(sorted(set(recorded.get("paths", []))))
    return recorded.get("head") == head and recorded_paths == tuple(paths)


def _cleanup_stale(sources: Path, *, ttl_seconds: int):
    now = time.time()
    for row in sources.glob(".incomplete-*"):
        try:
            if row.is_dir() and not row.is_symlink() and now - row.stat().st_mtime > ttl_seconds:
                shutil.rmtree(row, ignore_errors=True)
        except OSError:
            continue


def _archive_scoped(mirror, head, target, temporary, *, timeout, paths, max_archive_bytes):
    # Git archive on a promisor repository can hydrate the entire commit, even
    # with pathspecs. Archive an index-built tree containing only the selected blobs.
    env = {**_environment(), "GIT_INDEX_FILE": str(temporary / "index")}

    def git(*args, data=None):
        try:
            return subprocess.run(
                ["git", "--git-dir", str(mirror), "--literal-pathspecs", *args],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=timeout,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            raise DomainError("SOURCE_INVALID", 409, "无法生成限定范围的源码归档") from None

    entries = git("ls-tree", "-rz", head, "--", *paths)
    if not entries:
        raise DomainError("SOURCE_INVALID", 409, "配置的提取路径在来源中不存在")
    git("update-index", "-z", "--index-info", data=entries)
    tree = git("write-tree", "--missing-ok").decode().strip()
    (temporary / "index").unlink()
    _archive(mirror, tree, target, timeout=timeout, max_archive_bytes=max_archive_bytes)


def materialize(
    mirror: Path,
    head: str,
    sources: Path,
    *,
    settings: Settings | None = None,
    timeout: int | None = None,
    paths=(),
    scoped=False,
) -> Path:
    """Extract the locked commit into an immutable, content-addressed directory."""
    settings = settings if settings is not None else Settings()
    max_archive_bytes = settings.source_max_bytes + settings.source_archive_overhead_bytes
    if not SHA.fullmatch(head):
        raise DomainError("SOURCE_INVALID", 409, "来源 HEAD 无效")
    sources.mkdir(parents=True, exist_ok=True, mode=0o700)
    timeout = timeout if timeout is not None else settings.git_timeout_seconds
    _cleanup_stale(sources, ttl_seconds=settings.workspace_incomplete_ttl_seconds)
    scope = tuple(sorted(set(paths)))
    if any(not isinstance(path, str) or not path for path in scope):
        raise DomainError("SOURCE_INVALID", 409, "提取范围路径无效")
    name = head[:16] + (f"-{_scope_key(scope)}" if scope else "")
    target = sources / name
    marker = sources / f"{name}.json"
    if _marker_ok(target, marker, head, scope):
        return target
    archive_path = sources / f".{name}-{uuid.uuid4().hex}.tar"
    temporary = sources / f".{name}-{uuid.uuid4().hex}.tmp"
    temporary.mkdir(mode=0o700)
    try:
        if scoped and scope:
            _archive_scoped(
                mirror,
                head,
                archive_path,
                temporary,
                timeout=timeout,
                paths=scope,
                max_archive_bytes=max_archive_bytes,
            )
        else:
            existing = _existing_paths(mirror, head, scope, timeout=timeout) if scope else ()
            if scope and not existing:
                raise DomainError("SOURCE_INVALID", 409, "配置的提取路径在来源中不存在")
            _archive(
                mirror,
                head,
                archive_path,
                timeout=timeout,
                paths=existing,
                max_archive_bytes=max_archive_bytes,
            )
        try:
            if archive_path.stat().st_size > max_archive_bytes:
                raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码归档超过提取范围")
            with tarfile.open(archive_path, mode="r:") as archive:
                archive.extractall(temporary, filter=_filter(settings))
        except (tarfile.TarError, OSError):
            raise DomainError("SOURCE_INVALID", 409, "源码归档无法解包") from None
        if target.is_symlink():
            raise DomainError("SOURCE_CONFLICT", 409, "源码工作区包含不允许的链接")
        marker_tmp = sources / f".{name}-{uuid.uuid4().hex}.json.tmp"
        marker_tmp.write_text(json.dumps({"head": head, "paths": list(scope)}), encoding="utf-8")
        try:
            if target.exists():
                # A crash between rename and marker installation leaves an unmarked copy.
                trash = sources / f".incomplete-{uuid.uuid4().hex}"
                os.replace(target, trash)
                try:
                    os.replace(temporary, target)
                    os.replace(marker_tmp, marker)
                finally:
                    shutil.rmtree(trash, ignore_errors=True)
            else:
                os.replace(temporary, target)
                os.replace(marker_tmp, marker)
            return target
        except OSError:
            marker_tmp.unlink(missing_ok=True)
            if _marker_ok(target, marker, head, scope):
                return target
            raise DomainError("SOURCE_CONFLICT", 409, "源码工作区已被其他进程占用") from None
    finally:
        archive_path.unlink(missing_ok=True)
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
