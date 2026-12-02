"""GitHub Git Data API candidate commit builder."""

import time
from urllib.parse import quote

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


class GithubGitData:
    def __init__(
        self,
        network,
        base_url=None,
        token=None,
        guard=lambda: None,
        *,
        settings: Settings | None = None,
    ):
        self.settings = settings if settings is not None else Settings()
        self.network, self.base_url, self.token, self.guard = (
            network,
            (base_url or self.settings.github_api_base_url).rstrip("/"),
            token,
            guard,
        )

    def _json(self, method, path, body=None):
        self.guard()
        options = {"json": body}
        if self.token is not None:
            options["token"] = self.token
        response = self.network.request(method, f"{self.base_url}{path}", **options)
        if response.status_code == 404:
            raise DomainError("GITHUB_NOT_FOUND", 404, "GitHub Git Data 对象不存在")
        if response.status_code not in {200, 201}:
            raise DomainError(
                "GITHUB_DELIVERY_FAILED", 503, "GitHub Git Data 操作失败", retryable=True
            )
        return response.json()

    def blob(self, repository, content):
        import base64

        if isinstance(content, bytes):
            content, encoding = base64.b64encode(content).decode(), "base64"
        else:
            encoding = "utf-8"
        return self._json(
            "POST", f"/repos/{repository}/git/blobs", {"content": content, "encoding": encoding}
        )["sha"]

    def tree(self, repository, base_tree, entries):
        return self._json(
            "POST", f"/repos/{repository}/git/trees", {"base_tree": base_tree, "tree": entries}
        )["sha"]

    def get_commit(self, repository, sha):
        return self._json("GET", f"/repos/{repository}/git/commits/{sha}")

    def get_tree(self, repository, sha):
        return self._json("GET", f"/repos/{repository}/git/trees/{sha}?recursive=1")

    def commit(self, repository, message, tree, parent):
        return self._json(
            "POST",
            f"/repos/{repository}/git/commits",
            {
                "message": message,
                "tree": tree,
                "parents": [parent],
                "author": {
                    "name": self.settings.git_commit_author_name,
                    "email": self.settings.github_git_commit_author_email,
                    "date": "1970-01-01T00:00:00Z",
                },
                "committer": {
                    "name": self.settings.git_commit_author_name,
                    "email": self.settings.github_git_commit_author_email,
                    "date": "1970-01-01T00:00:00Z",
                },
            },
        )["sha"]

    def update_ref(self, repository, ref, sha, force=False, guard=None):
        path = f"/repos/{repository}/git/refs/{quote(ref, safe='')}"
        try:
            current = self._json("GET", path)
        except DomainError as error:
            if error.code != "GITHUB_NOT_FOUND":
                raise
            created = self._json(
                "POST", f"/repos/{repository}/git/refs", {"ref": f"refs/{ref}", "sha": sha}
            )
            current = None
            for attempt in range(self.settings.github_ref_verify_attempts):
                try:
                    current = self._json("GET", path)
                    break
                except DomainError as error:
                    if error.code != "GITHUB_NOT_FOUND":
                        raise
                    if attempt + 1 < self.settings.github_ref_verify_attempts:
                        time.sleep(self.settings.github_ref_verify_backoff_seconds * (attempt + 1))
            if current is None:
                raise DomainError(
                    "GITHUB_DELIVERY_FAILED",
                    503,
                    "GitHub candidate ref 创建回执暂不可确认",
                    retryable=True,
                ) from None
            if current.get("object", {}).get("sha") != sha:
                raise DomainError(
                    "SOURCE_CONFLICT", 409, "GitHub candidate ref 创建回执不一致"
                ) from None
            return created
        if current.get("object", {}).get("sha") == sha:
            return current
        if not force:
            raise DomainError("SOURCE_CONFLICT", 409, "GitHub candidate ref 已指向其他提交")
        return self._json("PATCH", path, {"sha": sha, "force": True})
