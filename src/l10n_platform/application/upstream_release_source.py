from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.sources.git_https import GitHttpsSource
from l10n_platform.application.incremental_workspace import materialize
from l10n_platform.application.project_service import T3_REFERENCE_GITLINKS
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project, UpstreamRelease


class UpstreamReleaseSource:
    def __init__(self, sessions, github, settings, *, source_factory=GitHttpsSource):
        self.sessions, self.github, self.settings = sessions, github, settings
        self.source_factory = source_factory

    @contextmanager
    def open(self, project_id, release_id, sha, guard, *, paths=None):
        with self.sessions() as db:
            release = db.get(UpstreamRelease, (project_id, release_id))
            project = db.get(Project, project_id)
            if (
                release is None
                or project is None
                or not project.enabled
                or release.commit_sha != sha
                or repository_name(project.upstream_url) != release.repository
            ):
                raise DomainError("SOURCE_CONFLICT", 409, "项目与发行来源锁不匹配")
            upstream = f"https://github.com/{release.repository}.git"
            tag = release.tag
            branch = bool(release_id < 0 and project.onboarding and tag.startswith("branch:"))
            if branch:
                tag = tag.removeprefix("branch:").rsplit(":", 1)[0]
            allowed = (
                T3_REFERENCE_GITLINKS
                if project.adapter_id == "t3code" and release.repository == "pingdotgg/t3code"
                else ()
            )
            snapshot = self.github.network_snapshot(db, project_id)
        guard()
        workspace = self.settings.workspace_root
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        source = self.source_factory(
            workspace,
            self.github.client(snapshot).network,
            timeout=self.settings.git_timeout_seconds,
            guard=guard,
            allowed_gitlinks=allowed,
        )
        with TemporaryDirectory(prefix="upstream-release-", dir=workspace) as temporary:
            directory = Path(temporary)
            source.fetch_release(
                directory,
                upstream,
                tag,
                sha,
                **({"branch": True} if branch else {}),
                **({"paths": paths} if paths is not None else {}),
            )
            guard()
            yield directory

    def incremental_root(self, project_id, release_id, sha, paths, guard):
        with self.sessions() as db:
            release = db.get(UpstreamRelease, (project_id, release_id))
            project = db.get(Project, project_id)
            snapshot = self.github.network_snapshot(db, project_id)
            if release is None or project is None or release.commit_sha != sha:
                raise DomainError("SOURCE_CONFLICT", 409, "项目与增量来源锁不匹配")
        guard()
        repository = release.repository
        client = self.github.client(snapshot)
        client.base_url = self.settings.github_api_base_url
        workspace = self.settings.workspace_root / project_id / "incremental" / sha[:16]
        return materialize(client, repository, sha, workspace, paths, guard, settings=self.settings)
