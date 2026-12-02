import hashlib
from urllib.parse import quote

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.sources.git_https import SHA
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project


class GithubReleaseDiscoverer:
    """Check the configured public upstream for a stable release or an explicitly pinned nightly."""

    def __init__(self, sessions, github, *, nightly_project_id=None, nightly_tag=None):
        self.sessions, self.github = sessions, github
        self.nightly_project_id, self.nightly_tag = nightly_project_id, nightly_tag

    def discover(self, project_id):
        with self.sessions() as db:
            project = db.get(Project, project_id)
            upstream = repository_name(project.upstream_url) if project else None
            if upstream is None:
                raise DomainError("SOURCE_INVALID", 409, "缺少有效的 GitHub 上游仓库")
            snapshot = self.github.network_snapshot(db, project_id)
            onboarding = bool(project.onboarding)
        client = self.github.client(snapshot)
        network, api_base_url = client.network, client.base_url
        pinned = self.nightly_tag if project_id == self.nightly_project_id else None
        selector = f"tags/{quote(pinned, safe='')}" if pinned else "latest"
        response = network.request("GET", f"{api_base_url}/repos/{upstream}/releases/{selector}")
        if response.status_code == 404 and pinned is None:
            if onboarding:
                return self._default_branch(network, upstream, api_base_url)
            return {"state": "NO_CHANGE"}
        if response.status_code != 200:
            raise DomainError("GITHUB_DISCOVERY_FAILED", 503, "GitHub 发行查询失败", retryable=True)
        release = response.json()
        if (
            not isinstance(release, dict)
            or not isinstance(release.get("tag_name"), str)
            or not release["tag_name"]
            or release.get("draft") is not False
            or release.get("prerelease") is not (pinned is not None)
            or (pinned is not None and release["tag_name"] != pinned)
        ):
            raise DomainError("SOURCE_INVALID", 409, "GitHub 未返回所请求的发行")
        tag, identity = release["tag_name"], release.get("id")
        if type(identity) is not int or not 0 < identity < 2**63 or len(tag) > 255:
            raise DomainError("SOURCE_INVALID", 409, "GitHub 发行标识无效")
        # Resolve the tag rather than target_commitish, which can be a mutable branch name.
        ref = quote(f"refs/tags/{tag}", safe="")
        response = network.request("GET", f"{api_base_url}/repos/{upstream}/commits/{ref}")
        if response.status_code != 200:
            raise DomainError(
                "GITHUB_DISCOVERY_FAILED", 503, "GitHub 发行提交查询失败", retryable=True
            )
        commit = response.json()
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise DomainError("SOURCE_INVALID", 409, "GitHub 发行提交无效")
        return {
            "state": "FOUND",
            "release": {
                "github_release_id": identity,
                "repository": upstream,
                "tag": tag,
                "commit_sha": sha,
            },
        }

    def _default_branch(self, network, upstream, api_base_url):
        base = f"{api_base_url}/repos/{upstream}"
        response = network.request("GET", base)
        if response.status_code != 200:
            raise DomainError(
                "GITHUB_DISCOVERY_FAILED", 503, "GitHub 默认分支查询失败", retryable=True
            )
        metadata = response.json()
        branch = metadata.get("default_branch") if isinstance(metadata, dict) else None
        if not isinstance(branch, str) or not branch or len(branch) > 200:
            raise DomainError("SOURCE_INVALID", 409, "默认分支无效")
        response = network.request(
            "GET", f"{base}/commits/{quote(f'refs/heads/{branch}', safe='')}"
        )
        if response.status_code != 200:
            raise DomainError(
                "GITHUB_DISCOVERY_FAILED", 503, "默认分支提交查询失败", retryable=True
            )
        commit = response.json()
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise DomainError("SOURCE_INVALID", 409, "默认分支提交无效")
        return {"state": "FOUND", "release": branch_release(upstream, branch, sha)}


def branch_release(upstream, branch, sha):
    # Negative IDs distinguish branch snapshots from GitHub release IDs.
    identity = -(
        int(hashlib.sha256(f"{upstream}:{branch}:{sha}".encode()).hexdigest()[:15], 16) + 1
    )
    return {
        "github_release_id": identity,
        "repository": upstream,
        "tag": f"branch:{branch}:{sha}",
        "commit_sha": sha,
    }
