"""Provision a dedicated Windows build repository using the project's GitHub connection."""

from dataclasses import asdict

from l10n_platform.application.windows_build import WindowsBuildRepository
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project, new_id
from l10n_platform.storage.transactions import write_transaction


class WindowsRepositoryProvisioner:
    def __init__(self, sessions, github, delivery, *, platform="windows"):
        self.sessions, self.github, self.delivery = sessions, github, delivery
        self.field = f"{platform}_repository"
        self.name_suffix = "build" if platform == "windows" else f"build-{platform}"

    def resolve(self, project_id, destination, *, fence):
        _, owner, _, source_repo_id, _, connection_id, installation_id = destination

        def authorize(db):
            run = fence(db)
            self.delivery.authorize_receipt(db, project_id, destination)
            project = db.get(Project, project_id)
            return run, project

        with write_transaction(self.sessions) as db:
            _, project = authorize(db)
            existing = getattr(project, self.field)
            proposed = f"{project.slug[:60]}-l10nflow-{self.name_suffix}-{project.id[:12]}"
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
            )
            if not existing.get("installation_verified"):
                self._verify_installation(
                    project_id, destination, fence, existing, target, snapshot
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
                "public": True,
            }
            with write_transaction(self.sessions) as db:
                _, project = authorize(db)
                if getattr(project, self.field) is not None:
                    raise DomainError("SOURCE_CONFLICT", 409, "专用构建仓创建意图已变化")
                setattr(project, self.field, intent)
            existing = intent
        public = existing.get("public") is True
        if repository is None:
            check = self.github.preflight(connection_id, owner, snapshot)
            if not check.get("ready") or check.get("owner_type") not in {"User", "Organization"}:
                raise DomainError("CAPABILITY_MISSING", 409, "GitHub 授权不足，无法创建专用构建仓")
            with write_transaction(self.sessions) as db:
                _, project = authorize(db)
                if getattr(project, self.field) != existing:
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
        target = WindowsBuildRepository(owner, name, repo_id, installation_id, public=public)
        # Once the repository ID is confirmed, never re-create by name if it disappears.
        with write_transaction(self.sessions) as db:
            _, project = authorize(db)
            if getattr(project, self.field) != existing:
                raise DomainError("SOURCE_CONFLICT", 409, "专用构建仓创建意图已变化")
            existing = {**existing, **asdict(target)}
            setattr(project, self.field, existing)
        self._verify_installation(project_id, destination, fence, existing, target, snapshot)
        return target

    def _verify_installation(self, project_id, destination, fence, expected, target, snapshot):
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
            if getattr(project, self.field) != expected:
                raise DomainError("SOURCE_CONFLICT", 409, "专用构建仓身份已变化")
            setattr(project, self.field, {**expected, "installation_verified": True})
