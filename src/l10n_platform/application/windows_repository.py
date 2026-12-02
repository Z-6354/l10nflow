"""Bind shared build repositories or provision an isolated private build target."""

from dataclasses import asdict

from l10n_platform.adapters.github.build_repository import check_build_repository, trusted_workflows
from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.github.workflow_ref import trusted_workflow_tag
from l10n_platform.application.windows_build import WindowsBuildRepository
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project, new_id
from l10n_platform.storage.transactions import write_transaction


def shared_build_target(settings, slug):
    configured = getattr(settings, "shared_build_repository", None)
    if configured is None:
        raise DomainError("CONFIG_BLOCKED", 409, "请先配置站点共享公开构建仓")
    owner, name = configured.casefold().split("/", 1)
    return WindowsBuildRepository(
        owner,
        name,
        settings.shared_build_repository_id,
        settings.shared_build_installation_id,
        public=True,
        branch=f"projects/{slug}",
    )


def authorize_shared_target(project, settings, target):
    if project.page_visibility != "public":
        raise DomainError("DESTINATION_DENIED", 409, "私有项目不能使用共享公开构建仓")
    if target != shared_build_target(settings, project.slug):
        raise DomainError("SOURCE_CONFLICT", 409, "共享构建仓身份或项目分支已变更")
    upstream = repository_name(project.upstream_url)
    if not upstream or f"{target.owner}/{target.name}" == upstream:
        raise DomainError("DESTINATION_DENIED", 409, "共享构建仓不能使用上游仓库")


def verify_shared_workflows(client, settings, target, *, guard, source_ids=()):
    repo = f"{target.owner}/{target.name}"
    guard()
    token = client.verify_repository(
        target.owner,
        target.name,
        target.repository_id,
        target.installation_id,
        client.installation_token(settings),
        permissions={
            "contents": "write",
            "workflows": "write",
            "actions": "write",
            "administration": "write",
        },
        allow_public=True,
    )
    preflight = check_build_repository(
        client,
        repo,
        token,
        settings=settings,
        repository_id=target.repository_id,
        source_repository_ids=source_ids,
        allow_dispatch=True,
        allow_public=True,
        require_public=True,
        trusted_workflows=trusted_workflows(settings.toolchains),
    )
    trusted_workflow_tag(
        client,
        repo,
        token,
        preflight["default_branch_sha"],
        settings=settings,
        create=True,
        guard=guard,
    )


class WindowsRepositoryProvisioner:
    def __init__(self, sessions, github, delivery, *, platform="windows"):
        self.sessions, self.github, self.delivery = sessions, github, delivery
        self.platform = platform

    def resolve(self, project_id, destination, *, fence):
        binding_id, owner, _, source_repo_id, _, connection_id, installation_id = destination

        def authorize(db):
            run = fence(db)
            self.delivery.authorize_receipt(db, project_id, destination)
            project = db.get(Project, project_id)
            return run, project

        with write_transaction(self.sessions) as db:
            _, project = authorize(db)
            existing = project.build_repository
            if binding_id == f"cloud:{project_id}":
                standalone_private = (
                    existing and not existing.get("branch") and existing.get("public") is not True
                )
                if standalone_private:
                    target = WindowsBuildRepository(
                        owner,
                        destination[2],
                        source_repo_id,
                        installation_id,
                        multi_platform=existing.get("multi_platform") is True,
                    )
                else:
                    target = shared_build_target(self.github.settings, project.slug)
                    authorize_shared_target(project, self.github.settings, target)
                expected = {**asdict(target), "installation_verified": True}
                if standalone_private:
                    # Creation intent metadata is not part of the verified build target.
                    existing = {key: existing[key] for key in expected if key in existing}
                if existing != expected or (
                    owner,
                    destination[2],
                    source_repo_id,
                    installation_id,
                ) != (target.owner, target.name, target.repository_id, target.installation_id):
                    raise DomainError("SOURCE_CONFLICT", 409, "缺少已核验的共享构建仓绑定")
                return target
            if existing is not None and existing.get("branch"):
                raise DomainError("SOURCE_CONFLICT", 409, "共享构建仓必须使用已锁定的补丁交付")
            existing = project.build_binding(self.platform)
            legacy = project.build_repository is None and existing is not None
            proposed = f"{project.slug[:60]}-l10nflow-build-{project.id[:12]}"
            if (
                project.page_visibility == "public"
                and getattr(self.github.settings, "shared_build_repository", None)
                and existing is None
            ):
                raise DomainError("CONFIG_BLOCKED", 409, "请先登记共享构建仓和项目分支")
            if existing is None or not existing.get("installation_verified"):
                snapshot = self.github.network_snapshot(db, project_id)
        if existing is not None and (
            existing["owner"] != owner or existing["installation_id"] != installation_id
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "构建仓与当前 GitHub 安装不一致")
        if existing is not None and existing.get("repository_id"):
            target = WindowsBuildRepository(
                owner,
                existing["name"],
                existing["repository_id"],
                installation_id,
                public=existing.get("public") is True,
                multi_platform=not legacy,
            )
            if not existing.get("installation_verified"):
                self._verify_installation(
                    project_id, destination, fence, existing, target, snapshot, legacy
                )
            return target
        name = existing["name"] if existing is not None else proposed
        client = self.github.client(snapshot)
        user_token = self.github.user_token(connection_id, snapshot)
        repository = client.get_repository(owner, name, user_token)
        if existing is None:
            if repository is not None:
                raise DomainError("REPOSITORY_CONFLICT", 409, "专用构建仓同名，禁止自动接管")
            intent = {
                "owner": owner,
                "name": name,
                "installation_id": installation_id,
                "operation_id": new_id(),
                "public": False,
            }
            with write_transaction(self.sessions) as db:
                _, project = authorize(db)
                if project.build_binding(self.platform) is not None:
                    raise DomainError("SOURCE_CONFLICT", 409, "专用构建仓创建意图已变化")
                project.build_repository = intent
            existing = intent
        public = existing.get("public") is True
        if repository is None:
            check = self.github.preflight(connection_id, owner, snapshot)
            if not check.get("ready") or check.get("owner_type") not in {"User", "Organization"}:
                raise DomainError("CAPABILITY_MISSING", 409, "GitHub 授权不足，无法创建专用构建仓")
            with write_transaction(self.sessions) as db:
                _, project = authorize(db)
                if project.build_binding(self.platform) != existing:
                    raise DomainError("SOURCE_CONFLICT", 409, "专用构建仓创建意图已变化")
            try:
                repository = client.create_repository(
                    owner,
                    name,
                    check["owner_type"],
                    existing["operation_id"],
                    user_token,
                    initialize=True,
                    private=not public,
                )
            except DomainError as error:
                if error.code != "REPOSITORY_CONFLICT":
                    raise
                repository = client.get_repository(owner, name, user_token)
                if repository is None:
                    raise
        repo_id = repository.get("id")
        if (
            type(repo_id) is not int
            or repo_id <= 0
            or repo_id == source_repo_id
            or (
                repository.get("visibility") != "public"
                if public
                else repository.get("private") is not True
            )
            or str(repository.get("full_name", "")).casefold() != f"{owner}/{name}".casefold()
            or repository.get("description") != f"L10nFlow operation:{existing['operation_id']}"
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "远端构建仓与创建意图不匹配，禁止接管")
        target = WindowsBuildRepository(
            owner,
            name,
            repo_id,
            installation_id,
            public=public,
            multi_platform=not legacy,
        )
        # Once the repository ID is confirmed, never re-create by name if it disappears.
        with write_transaction(self.sessions) as db:
            _, project = authorize(db)
            if project.build_binding(self.platform) != existing:
                raise DomainError("SOURCE_CONFLICT", 409, "专用构建仓创建意图已变化")
            existing = {**existing, **asdict(target)}
            self._save(project, existing, legacy)
        self._verify_installation(
            project_id, destination, fence, existing, target, snapshot, legacy
        )
        return target

    def _verify_installation(
        self, project_id, destination, fence, expected, target, snapshot, legacy
    ):
        client = self.github.client(snapshot)
        try:
            client.verify_repository(
                target.owner,
                target.name,
                target.repository_id,
                target.installation_id,
                client.installation_token(self.github.settings),
                permissions={"contents": "write", "workflows": "write", "actions": "read"},
                **({"allow_public": True} if target.public else {}),
            )
        except DomainError as error:
            if error.code in {"CAPABILITY_MISSING", "REPOSITORY_CONFLICT"}:
                raise DomainError(
                    "WINDOWS_BUILD_REPOSITORY_ACCESS",
                    409,
                    "专用构建仓已创建；请将该仓库加入 GitHub App 安装授权范围并检查权限",
                ) from None
            raise
        with write_transaction(self.sessions) as db:
            fence(db)
            self.delivery.authorize_receipt(db, project_id, destination)
            project = db.get(Project, project_id)
            if project.build_binding(self.platform) != expected:
                raise DomainError("SOURCE_CONFLICT", 409, "专用构建仓身份已变化")
            self._save(project, {**expected, "installation_verified": True}, legacy)

    def _save(self, project, record, legacy):
        if legacy:
            project.legacy_build_repositories = {
                **project.legacy_build_repositories,
                self.platform: record,
            }
        else:
            project.build_repository = record
