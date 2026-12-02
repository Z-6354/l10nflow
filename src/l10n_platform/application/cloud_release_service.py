"""Publish complete shared builds without mixing artifacts across localization runs."""

import logging
from contextlib import ExitStack

from sqlalchemy import select

from l10n_platform.adapters.deploy.web_atomic import project_lock
from l10n_platform.adapters.github.project_release import ProjectRelease
from l10n_platform.application.github_service import GithubService
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact, Project, Release, Run, RunStep
from l10n_platform.storage.transactions import write_transaction

logger = logging.getLogger(__name__)
ASSETS = {
    "windows": "windows-x64.exe",
    "linux": "linux-x64.AppImage",
    "web": "web-bundle.zip",
    "android": "app-release.apk",
}


class CloudReleaseService:
    def __init__(self, sessions, settings, store, github: GithubService, *, r2=None):
        self.sessions, self.settings, self.store, self.github = sessions, settings, store, github
        self.r2 = r2

    def tick(self):
        repository = getattr(self.settings, "shared_build_repository", None)
        if not repository:
            return
        repo_id = self.settings.shared_build_repository_id
        installation_id = self.settings.shared_build_installation_id
        with self.sessions() as db:
            projects = list(
                db.scalars(select(Project.id).where(Project.page_visibility == "public"))
            )
        for project_id in projects:
            try:
                with project_lock(self.settings.workspace_root / "cloud-release" / project_id):
                    self._publish_latest(project_id, repository, repo_id, installation_id)
            except (DomainError, OSError) as error:
                logger.warning("Cloud release for %s failed (%s)", project_id, type(error).__name__)

    def _publish_latest(self, project_id, repository, repo_id, installation_id):
        with self.sessions() as db:
            project = db.get(Project, project_id)
            binding = getattr(project, "build_repository", None) or {}
            if (
                not project.enabled
                or project.page_visibility != "public"
                or not binding.get("installation_verified")
                or binding.get("branch") != f"projects/{project.slug}"
                or binding.get("repository_id") != repo_id
                or binding.get("installation_id") != installation_id
                or f"{binding.get('owner')}/{binding.get('name')}".casefold()
                != repository.casefold()
            ):
                return
            candidate = self._latest_complete(db, project_id)
            if candidate is None:
                return
            parent, commit, artifacts = candidate
            parent_id = parent.id
            slug = project.slug
            tag = f"{slug}/v-l10nflow-{parent.created_at:012d}-{parent_id}"
            snapshot = self.github.network_snapshot(db, project_id)

        client = self.github.client(snapshot)
        owner, name = repository.split("/", 1)
        token = client.verify_repository(
            owner,
            name,
            repo_id,
            installation_id,
            client.installation_token(self.settings),
            permissions={"contents": "write"},
            allow_public=True,
        )
        if client.get_repository(owner, name, token).get("visibility") != "public":
            raise DomainError("SOURCE_CONFLICT", 409, "共享构建仓不再公开")
        with ExitStack() as stack:
            assets = {
                ASSETS[platform]: (
                    stack.enter_context(self.store.open_for_publish(artifact, r2=self.r2)),
                    artifact.size,
                    artifact.sha256,
                )
                for platform, artifact in artifacts.items()
            }
            ProjectRelease(client, repository, token, slug, settings=self.settings).reconcile(
                tag, commit, assets
            )
        with write_transaction(self.sessions) as db:
            parent = db.get(Run, parent_id)
            parent.result = {**(parent.result or {}), "cloud_release": tag}

    @staticmethod
    def _latest_complete(db, project_id):
        project = db.get(Project, project_id)
        platforms = set(project.platforms or ()) if project is not None else set()
        if not platforms or not platforms.issubset(ASSETS):
            return None
        parents = db.scalars(
            select(Run)
            .where(
                Run.project_id == project_id,
                Run.state == "SUCCEEDED",
                Run.spec["upstream_release_id"].as_integer().is_not(None),
                Run.spec["shared_run_id"].as_string().is_(None),
            )
            .order_by(Run.created_at.desc(), Run.id.desc())
        )
        for parent in parents:
            if (parent.result or {}).get("cloud_release"):
                break
            commit = (
                db.scalar(
                    select(RunStep.result).where(
                        RunStep.run_id == parent.id,
                        RunStep.name == "COMMIT",
                        RunStep.state == "SUCCEEDED",
                    )
                )
                or {}
            )
            candidate_sha = commit.get("candidate_sha")
            if not candidate_sha:
                continue
            artifacts = {}
            children = db.execute(
                select(Run, RunStep)
                .join(RunStep, RunStep.run_id == Run.id)
                .where(
                    Run.project_id == project_id,
                    Run.spec["shared_run_id"].as_string() == parent.id,
                    RunStep.name == "PUBLISH",
                    RunStep.state == "SUCCEEDED",
                )
            )
            for child, step in children:
                platform = child.spec.get("scheduled_platform")
                if platform not in platforms:
                    continue
                artifact = db.get(Artifact, (step.result or {}).get("artifact_id") or "")
                if (
                    artifact is None
                    or artifact.project_id != project_id
                    or artifact.release_id is None
                ):
                    continue
                release = db.get(Release, artifact.release_id)
                if (
                    release
                    and release.project_id == project_id
                    and release.platform == platform
                    and release.state == "PUBLISHED"
                    and artifact.candidate_sha == candidate_sha
                    and artifact.stage == "final"
                    and artifact.visibility == "public"
                    and artifact.kind == ("web_bundle" if platform == "web" else "installer")
                    and artifact.id in (release.release_lock or {}).get("artifact_ids", [])
                ):
                    artifacts[platform] = artifact
            if artifacts.keys() == platforms:
                return parent, candidate_sha, artifacts
        return None
