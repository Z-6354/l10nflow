import base64
import gzip
import hashlib
import json

from sqlalchemy import select

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.github.trusted_snapshot import snapshot_policy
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
    def _source_binding(db, project_id):
        return db.scalar(
            select(RepositoryBinding).where(
                RepositoryBinding.project_id == project_id,
                RepositoryBinding.role == "source",
            )
        )

    @classmethod
    def _destination(cls, db, project_id):
        project = db.get(Project, project_id)
        binding = cls._source_binding(db, project_id)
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

    @classmethod
    def _patch_destination(cls, db, project_id):
        project = db.get(Project, project_id)
        saved = (project.build_repository or {}) if project else {}
        shared = bool(saved.get("branch"))
        if not shared and (
            not saved.get("installation_verified")
            or saved.get("public") is True
            or cls._source_binding(db, project_id) is not None
        ):
            return cls._destination(db, project_id)
        owner, name = saved.get("owner"), saved.get("name")
        repository_id, installation_id = saved.get("repository_id"), saved.get("installation_id")
        repo = repository_name(f"https://github.com/{owner}/{name}.git")
        if (
            not project.enabled
            or saved.get("installation_verified") is not True
            or (
                shared
                and (
                    project.page_visibility != "public"
                    or saved.get("public") is not True
                    or saved.get("branch") != f"projects/{project.slug}"
                )
            )
            or not owner
            or not name
            or repo is None
            or repo == repository_name(project.upstream_url)
            or type(repository_id) is not int
            or repository_id <= 0
            or type(installation_id) is not int
            or installation_id <= 0
        ):
            raise DomainError("CAPABILITY_MISSING", 409, "缺少已核验的共享构建仓配置")
        return (
            f"cloud:{project_id}",
            owner,
            name,
            repository_id,
            f"https://github.com/{owner}/{name}.git",
            None,
            installation_id,
        )

    def freeze_patch(self, project_id, head, candidate, timestamp, files, guard):
        guard()
        with self.sessions() as db:
            destination = self._patch_destination(db, project_id)
            project = db.get(Project, project_id)
            repository = repository_name(project.upstream_url)
            slug = project.slug
        raw = json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        patch = gzip.compress(raw, mtime=0)
        if (
            not 0 < len(files) <= self.settings.max_patch_files
            or len(raw) > self.settings.max_patch_expanded_bytes
            or len(patch) > self.settings.max_patch_bytes
        ):
            raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "译文补丁超过处理范围")
        return {
            "candidate_sha": candidate,
            "source_head": head,
            "github_repo_id": destination[3],
            "patch_lock": {
                "source_repository": repository,
                "source_sha": head,
                "project_slug": slug,
                "timestamp": timestamp,
                "patch_sha256": hashlib.sha256(patch).hexdigest(),
                "snapshot_policy": snapshot_policy(self.settings),
            },
            "_translation_patch": base64.b64encode(patch).decode("ascii"),
            "_delivery_destination": destination,
        }

    def _push_git_data(self, project_id, run_id, directory, sha, guard):
        import subprocess

        from l10n_platform.adapters.github.git_data import GithubGitData

        with self.sessions() as db:
            destination = self._destination(db, project_id)
            _, owner, name, repo_id, _, _, _ = destination
            snapshot = self.github.network_snapshot(db, project_id)
        client = self.github.client(snapshot)
        app_token = client.installation_token(self.settings)
        token = client.verify_repository(owner, name, repo_id, destination[6], app_token)

        def delivery_guard():
            guard()
            with self.sessions() as db:
                self.authorize_receipt(db, project_id, destination)

        delivery_guard()
        git = GithubGitData(
            client.network, token=token, guard=delivery_guard, settings=self.settings
        )
        delivery_guard()
        parent = subprocess.check_output(
            ["git", "-C", directory, "rev-parse", f"{sha}^"], text=True
        ).strip()
        delivery_guard()
        parent_tree = git.get_commit(f"{owner}/{name}", parent)["tree"]["sha"]
        listing = subprocess.check_output(
            [
                "git",
                "-C",
                directory,
                "ls-tree",
                "-r",
                "-z",
                "--format=%(objectmode) %(objecttype) %(objectname) %(path)",
                sha,
            ]
        )
        entries = []
        for record in listing.rstrip(b"\0").split(b"\0"):
            mode, kind, blob_sha, raw_path = record.split(b" ", 3)
            delivery_guard()
            path = raw_path.decode("utf-8")
            if kind == b"commit":
                entries.append(
                    {
                        "path": path,
                        "mode": mode.decode(),
                        "type": "commit",
                        "sha": blob_sha.decode(),
                    }
                )
                continue
            if kind != b"blob":
                continue
            data = subprocess.check_output(["git", "-C", directory, "show", f"{sha}:{path}"])
            blob = git.blob(f"{owner}/{name}", data)
            entries.append({"path": path, "mode": mode.decode(), "type": "blob", "sha": blob})
        candidate_paths = {entry["path"] for entry in entries}
        parent_tree_data = git.get_tree(f"{owner}/{name}", parent_tree)
        if parent_tree_data.get("truncated"):
            raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "GitHub 父树不完整")
        for parent_entry in parent_tree_data.get("tree", []):
            if (
                parent_entry.get("type") in {"blob", "commit"}
                and parent_entry.get("path") not in candidate_paths
            ):
                entries.append(
                    {
                        "path": parent_entry["path"],
                        "mode": parent_entry.get("mode", "100644"),
                        "type": parent_entry.get("type", "blob"),
                        "sha": None,
                    }
                )
        delivery_guard()
        tree = git.tree(f"{owner}/{name}", parent_tree, entries)
        local_tree = subprocess.check_output(
            ["git", "-C", directory, "rev-parse", f"{sha}^{{tree}}"], text=True
        ).strip()
        if tree != local_tree:
            raise DomainError("SOURCE_CONFLICT", 409, "Git Data tree 与冻结候选不一致")
        delivery_guard()
        commit = git.commit(f"{owner}/{name}", f"l10nflow candidate {run_id}", tree, parent)
        ref = f"heads/l10nflow/candidate/{run_id}"
        delivery_guard()
        git.update_ref(f"{owner}/{name}", ref, commit, force=False)
        return {
            "candidate_sha": commit,
            "candidate_ref": f"refs/{ref}",
            "github_repo_id": repo_id,
            "_delivery_destination": destination,
        }

    def authorize_receipt(self, db, project_id, destination):
        # The caller supplies the same BEGIN IMMEDIATE transaction that persists the receipt.
        if destination and destination[0] == f"cloud:{project_id}":
            actual = self._patch_destination(db, project_id)
        else:
            actual = self._destination(db, project_id)
        if actual != tuple(destination or ()):
            raise DomainError("SOURCE_CONFLICT", 409, "本轮汉化交付的仓库绑定已变更")

    def push(self, project_id, run_id, directory, sha, guard):
        guard()
        if self.settings.github_incremental_mode:
            return self._push_git_data(project_id, run_id, directory, sha, guard)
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
            settings=self.settings,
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
