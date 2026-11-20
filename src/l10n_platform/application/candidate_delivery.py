from sqlalchemy import select

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.sources.git_https import GitHttpsSource
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    GithubConnection,
    Operation,
    Project,
    RepositoryBinding,
    RepositoryJob,
)


class GithubCandidateDelivery:
    """Create only the run's immutable branch in its verified private repository."""

    def __init__(self, sessions, github, settings, *, source_factory=GitHttpsSource):
        self.sessions, self.github, self.settings = sessions, github, settings
        self.source_factory = source_factory

    @staticmethod
    def _destination(db, project_id):
        project = db.get(Project, project_id)
        binding = db.scalar(
            select(RepositoryBinding).where(
                RepositoryBinding.project_id == project_id,
                RepositoryBinding.role == "source",
            )
        )
        connection = db.scalar(
            select(GithubConnection)
            .join(RepositoryJob, RepositoryJob.connection_id == GithubConnection.id)
            .join(Operation, Operation.id == RepositoryJob.operation_id)
            .where(
                RepositoryJob.project_id == project_id,
                Operation.project_id == project_id,
                Operation.state == "SUCCEEDED",
            )
        )
        if (
            project is None
            or not project.enabled
            or binding is None
            or not binding.verified_refs
            or connection is None
            or connection.owner.casefold() != binding.owner.casefold()
        ):
            raise DomainError("CAPABILITY_MISSING", 409, "缺少可用的私有本地化仓库绑定")
        owner, name, repo_id = binding.owner, binding.name, binding.github_repo_id
        target = f"https://github.com/{owner}/{name}.git"
        if repository_name(target) != repository_name(binding.url) or repository_name(target) in (
            None,
            repository_name(project.upstream_url),
        ):
            raise DomainError("DESTINATION_DENIED", 422, "候选提交只能推送到本地化仓库")
        if not connection.enabled:
            raise DomainError("CREDENTIAL_REVOKED", 409, "本地化仓库连接已撤销")
        return (binding.id, owner, name, repo_id, target, connection.id, connection.installation_id)

    def authorize_receipt(self, db, project_id, destination):
        # The caller supplies the same BEGIN IMMEDIATE transaction that persists the receipt.
        if self._destination(db, project_id) != destination:
            raise DomainError("SOURCE_CONFLICT", 409, "本轮汉化交付的仓库绑定已变更")

    def push(self, project_id, run_id, directory, sha, guard):
        guard()
        with self.sessions() as db:
            destination = self._destination(db, project_id)
            _, owner, name, repo_id, target, _, installation_id = destination
            snapshot = self.github.network_snapshot(db, project_id)

        def delivery_guard():
            guard()
            # Re-read project, binding and connection on every Git command and in long commands.
            with self.sessions() as db:
                self.authorize_receipt(db, project_id, destination)

        client = self.github.client(snapshot)
        token = client.verify_repository(
            owner, name, repo_id, installation_id, client.installation_token(self.settings)
        )
        delivery_guard()
        source = self.source_factory(
            self.settings.workspace_root,
            client.network,
            timeout=self.settings.git_timeout_seconds,
            guard=delivery_guard,
        )
        ref = source.push_candidate(directory, target, token, run_id, sha)
        delivery_guard()
        return {
            "candidate_sha": sha,
            "candidate_ref": ref,
            "github_repo_id": repo_id,
            "_delivery_destination": destination,
        }
