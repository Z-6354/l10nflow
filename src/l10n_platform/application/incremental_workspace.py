"""Materialize only configured source paths through GitHub tree/blob APIs."""

from pathlib import Path

from l10n_platform.adapters.github.incremental import GithubIncrementalSource
from l10n_platform.domain.errors import DomainError


def materialize(client, repository, head, destination, paths):
    api = GithubIncrementalSource(client.network, getattr(client, "base_url", None))
    tree_response = client.network.request(
        "GET", f"{client.base_url}/repos/{repository}/git/trees/{head}?recursive=1"
    )
    if tree_response.status_code != 200 or tree_response.json().get("truncated"):
        raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "GitHub 文件树不完整")
    allowed = tuple(paths or ())
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=True)
    count = 0
    for entry in tree_response.json().get("tree", []):
        path = entry.get("path", "")
        if (
            entry.get("type") != "blob"
            or not path
            or (
                allowed
                and not any(path == p or path.startswith(p.rstrip("/") + "/") for p in allowed)
            )
        ):
            continue
        if (
            ".." in Path(path).parts
            or Path(path).is_absolute()
            or entry.get("size", 0) > 2 * 1024 * 1024 * 1024
        ):
            raise DomainError("SOURCE_INVALID", 409, "GitHub 源文件路径或大小无效")
        blob = api.blob(repository, entry["sha"])
        if blob.get("encoding") != "base64":
            raise DomainError("SOURCE_INVALID", 409, "GitHub blob 编码无效")
        import base64

        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(blob.get("content", "")))
        count += 1
    if not count:
        raise DomainError("SOURCE_INVALID", 409, "未找到配置的源文件")
    return root
