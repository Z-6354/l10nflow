"""Materialize only configured source paths through GitHub tree/blob APIs."""

import base64
import shutil
import uuid
from pathlib import Path

from l10n_platform.adapters.github.incremental import GithubIncrementalSource
from l10n_platform.domain.errors import DomainError


def materialize(client, repository, head, destination, paths, guard=lambda: None):
    api = GithubIncrementalSource(client.network, getattr(client, "base_url", None))
    tree_response = client.network.request(
        "GET", f"{client.base_url}/repos/{repository}/git/trees/{head}?recursive=1"
    )
    if tree_response.status_code != 200 or tree_response.json().get("truncated"):
        raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "GitHub 文件树不完整")
    allowed = tuple(paths or ())
    if not allowed:
        raise DomainError("CONFIG_BLOCKED", 409, "增量模式必须配置明确源文件路径")
    root = Path(destination)
    staging = root.parent / f".{root.name}.{uuid.uuid4().hex}.tmp"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        count = 0
        for entry in tree_response.json().get("tree", []):
            path = entry.get("path", "")
            if (
                entry.get("type") != "blob"
                or not path
                or not any(
                    path == item or path.startswith(item.rstrip("/") + "/") for item in allowed
                )
            ):
                continue
            if (
                ".." in Path(path).parts
                or Path(path).is_absolute()
                or entry.get("size", 0) > 2 * 1024 * 1024 * 1024
            ):
                raise DomainError("SOURCE_INVALID", 409, "GitHub 源文件路径或大小无效")
            guard()
            blob = api.blob(repository, entry["sha"])
            if blob.get("encoding") != "base64":
                raise DomainError("SOURCE_INVALID", 409, "GitHub blob 编码无效")
            target = staging / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(blob.get("content", "")))
            count += 1
        if not count:
            raise DomainError("SOURCE_INVALID", 409, "未找到配置的源文件")
        guard()
        if root.exists() and root.is_symlink():
            raise DomainError("SOURCE_CONFLICT", 409, "增量工作区包含链接")
        old = root.with_name(f".{root.name}.{uuid.uuid4().hex}.old")
        if root.exists():
            root.rename(old)
        staging.rename(root)
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)
        return root
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
