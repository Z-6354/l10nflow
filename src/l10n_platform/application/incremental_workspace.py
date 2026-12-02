"""Materialize only configured source paths through GitHub tree/blob APIs."""

import base64
import shutil
import uuid
from pathlib import Path

from l10n_platform.adapters.github.incremental import GithubIncrementalSource
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


def materialize(
    client,
    repository,
    head,
    destination,
    paths,
    guard=lambda: None,
    *,
    settings: Settings | None = None,
):
    settings = settings or Settings()
    api = GithubIncrementalSource(client.network, getattr(client, "base_url", None))
    tree_response = client.network.request(
        "GET", f"{client.base_url}/repos/{repository}/git/trees/{head}?recursive=1"
    )
    if tree_response.status_code != 200 or tree_response.json().get("truncated"):
        raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "GitHub 文件树不完整")
    allowed = tuple(paths or ())
    if not allowed:
        raise DomainError("CONFIG_BLOCKED", 409, "增量模式必须配置明确源文件路径")
    requested = Path(destination)
    root = requested.parent / f"{requested.name}-{uuid.uuid4().hex}"
    staging = root.parent / f".{root.name}.tmp"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        count = total = 0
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
                or entry.get("size", 0) > settings.source_max_bytes
            ):
                raise DomainError("SOURCE_INVALID", 409, "GitHub 源文件路径或大小无效")
            if count >= settings.source_max_files:
                raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码文件数量超过提取范围")
            guard()
            blob = api.blob(repository, entry["sha"])
            if blob.get("encoding") != "base64":
                raise DomainError("SOURCE_INVALID", 409, "GitHub blob 编码无效")
            data = base64.b64decode(blob.get("content", ""))
            total += len(data)
            if total > settings.source_max_bytes:
                raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "源码解包大小超过提取范围")
            target = staging / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            count += 1
        if not count:
            raise DomainError("SOURCE_INVALID", 409, "未找到配置的源文件")
        guard()
        if root.exists():
            raise DomainError("SOURCE_CONFLICT", 409, "增量工作区目标已存在")
        staging.rename(root)
        return root
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
