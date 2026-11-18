from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project


class GithubReleaseDiscoverer:
    """Check the configured public upstream for a stable release."""

    def __init__(self, sessions, github):
        self.sessions, self.github = sessions, github

    def discover(self, project_id):
        with self.sessions() as db:
            project = db.get(Project, project_id)
            upstream = repository_name(project.upstream_url) if project else None
            if upstream is None:
                raise DomainError("SOURCE_INVALID", 409, "缺少有效的 GitHub 上游仓库")
            snapshot = self.github.network_snapshot(db, project_id)
        network = self.github.client(snapshot).network
        response = network.request(
            "GET", f"https://api.github.com/repos/{upstream}/releases/latest"
        )
        if response.status_code == 404:
            return {"state": "NO_CHANGE"}
        if response.status_code != 200:
            raise DomainError("GITHUB_DISCOVERY_FAILED", 503, "GitHub 发行查询失败", retryable=True)
        release = response.json()
        if (
            not isinstance(release, dict)
            or not isinstance(release.get("tag_name"), str)
            or not release["tag_name"]
            or release.get("draft") is not False
            or release.get("prerelease") is not False
        ):
            raise DomainError("SOURCE_INVALID", 409, "GitHub 未返回有效的稳定发行")
        return {"state": "FOUND"}
