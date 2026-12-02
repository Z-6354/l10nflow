"""Lightweight GitHub API source access with ETag and Git Data helpers."""

from dataclasses import dataclass
from urllib.parse import quote

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


@dataclass(frozen=True)
class HeadResult:
    sha: str | None
    etag: str | None
    not_modified: bool = False


class GithubIncrementalSource:
    def __init__(self, network, base_url=None, *, settings: Settings | None = None):
        settings = settings if settings is not None else Settings()
        self.network, self.base_url = (
            network,
            (base_url or settings.github_api_base_url).rstrip("/"),
        )

    def head(self, repository, ref, etag=None):
        headers = {"Accept": "application/vnd.github+json"}
        if etag:
            headers["If-None-Match"] = etag
        response = self.network.request(
            "GET",
            f"{self.base_url}/repos/{repository}/commits/{quote(ref, safe='')}",
            headers=headers,
        )
        if response.status_code == 304:
            return HeadResult(None, etag, True)
        if response.status_code != 200:
            raise DomainError("GITHUB_DISCOVERY_FAILED", 503, "GitHub 提交查询失败", retryable=True)
        return HeadResult(response.json().get("sha"), response.headers.get("etag"))

    def compare(self, repository, base, head):
        response = self.network.request(
            "GET",
            f"{self.base_url}/repos/{repository}/compare/"
            f"{quote(base, safe='')}...{quote(head, safe='')}",
        )
        if response.status_code != 200:
            raise DomainError("GITHUB_DISCOVERY_FAILED", 503, "GitHub 增量比较失败", retryable=True)
        return response.json()

    def blob(self, repository, sha):
        response = self.network.request(
            "GET", f"{self.base_url}/repos/{repository}/git/blobs/{sha}"
        )
        if response.status_code != 200:
            raise DomainError("SOURCE_INVALID", 409, "GitHub blob 不可用")
        return response.json()
