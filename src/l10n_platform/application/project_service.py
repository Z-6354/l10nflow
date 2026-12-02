import time
from dataclasses import asdict

from sqlalchemy import select, update

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.sources.git_https import GitHttpsSource
from l10n_platform.application.windows_repository import (
    authorize_shared_target,
    shared_build_target,
    verify_shared_workflows,
)
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import (
    GithubConnection,
    Operation,
    OutboxRecord,
    Project,
    RepositoryBinding,
    RepositoryJob,
)
from l10n_platform.storage.transactions import write_transaction

SHARED_BUILD_PHASE = "BUILD_WORKFLOWS_VERIFYING"

T3_REFERENCE_GITLINKS = frozenset(
    {
        ".repos/alchemy-effect/submodules/distilled",
        ".repos/alchemy-effect/submodules/floci",
    }
)


class ProjectService:
    def __init__(self, sessions, github, vault, settings, *, source_factory=GitHttpsSource):
        self.sessions, self.github, self.vault, self.settings = sessions, github, vault, settings
        self.source_factory = source_factory

    def enqueue(self, db, actor, project_id, connection_id):
        project = db.get(Project, project_id)
        connection = db.get(GithubConnection, connection_id)
        if not project:
            raise DomainError("NOT_FOUND", 404, "项目不存在")
        if not connection or not connection.enabled:
            raise DomainError("CREDENTIAL_REVOKED", 409, "GitHub 连接不存在或已撤销")
        if connection.owner.casefold() != project.owner.casefold():
            raise DomainError("CAPABILITY_MISSING", 409, "GitHub 安装不属于项目指定 owner")
        self.github.require_configured()
        snapshot = self.github.network_snapshot(db, project_id)
        operation = db.scalar(select(Operation).where(Operation.project_id == project_id))
        rebind_shared = (
            operation.state == "SUCCEEDED"
            and operation.phase == "HISTORY_VERIFIED"
            and project.page_visibility == "public"
            and project.build_repository is None
            and getattr(self.settings, "shared_build_repository", None)
        )
        if operation.state == "SUCCEEDED" and not rebind_shared:
            return operation
        job = db.get(RepositoryJob, operation.id)
        if job and job.lease_expires_at > int(time.time()):
            raise DomainError("OPERATION_RUNNING", 409, "建仓操作正在执行")
        if operation.state == "FAILED":
            raise DomainError(
                "SOURCE_CONFLICT", 409, "建仓已因冲突停止，请先核对冲突，禁止自动接管"
            )
        if job:
            audit(
                db,
                actor.id,
                "REPOSITORY_RECOVERY_GENERATION",
                operation.id,
                project_id,
                {
                    "previous_network": job.network_snapshot,
                    "previous_connection": job.connection_id,
                    "new_network": snapshot,
                    "new_connection": connection_id,
                },
            )
            job.connection_id, job.network_snapshot = connection_id, snapshot
            job.request_cancelled, job.next_retry_at = False, 0
            job.lease_token += 1
        else:
            db.add(
                RepositoryJob(
                    operation_id=operation.id,
                    project_id=project_id,
                    connection_id=connection_id,
                    network_snapshot=snapshot,
                    created_at=int(time.time()),
                )
            )
        # Persist the shared path across retries without discarding the legacy import state.
        shared_queued = rebind_shared or operation.phase == SHARED_BUILD_PHASE
        phase = SHARED_BUILD_PHASE if shared_queued else "QUEUED"
        operation.state, operation.phase, operation.code = "PENDING", phase, ""
        audit(
            db,
            actor.id,
            "REPOSITORY_SETUP_QUEUED",
            operation.id,
            project_id,
            {"network": snapshot, "connection_id": connection_id},
        )
        return operation

    def claim(self, operation_id):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            operation = db.get(Operation, operation_id)
            if not operation or operation.state in ("SUCCEEDED", "FAILED", "CANCELLED"):
                return None
            token = db.execute(
                update(RepositoryJob)
                .where(
                    RepositoryJob.operation_id == operation_id,
                    RepositoryJob.lease_expires_at <= now,
                    RepositoryJob.next_retry_at <= now,
                    RepositoryJob.request_cancelled.is_(False),
                )
                .values(
                    lease_token=RepositoryJob.lease_token + 1,
                    lease_expires_at=now + self.settings.operation_lease_seconds,
                    attempts=RepositoryJob.attempts + 1,
                )
                .returning(RepositoryJob.lease_token)
            ).scalar()
            if token is None:
                return None
            operation.state, operation.code = "RUNNING", ""
            audit(
                db,
                "controller",
                "REPOSITORY_ATTEMPT_STARTED",
                operation_id,
                operation.project_id,
                {"lease_token": token},
            )
            return token

    def fence(self, db, operation_id, token):
        job = db.get(RepositoryJob, operation_id, populate_existing=True)
        if (
            not job
            or job.lease_token != token
            or job.request_cancelled
            or job.lease_expires_at <= int(time.time())
        ):
            raise DomainError("STALE_LEASE", 409, "租约已失效，迟到结果不再推进状态")
        connection = db.get(GithubConnection, job.connection_id, populate_existing=True)
        if not connection or not connection.enabled:
            raise DomainError("CREDENTIAL_REVOKED", 409, "GitHub 连接已撤销")
        return job

    def stage(self, operation_id, token, phase):
        with write_transaction(self.sessions) as db:
            job = self.fence(db, operation_id, token)
            job.lease_expires_at = int(time.time()) + self.settings.operation_lease_seconds
            db.get(Operation, operation_id).phase = phase

    def guard(self, operation_id, token):
        with write_transaction(self.sessions) as db:
            job = self.fence(db, operation_id, token)
            job.lease_expires_at = int(time.time()) + self.settings.operation_lease_seconds

    def step(self, operation_id):
        token = self.claim(operation_id)
        if token is None:
            return False
        try:
            self.execute(operation_id, token)
        except DomainError as exc:
            self.fail(operation_id, token, exc)
        except Exception:
            self.fail(
                operation_id, token, DomainError("INTERNAL_ERROR", 500, "建仓内部错误，候选已停止")
            )
        return True

    def execute(self, operation_id, token):
        with self.sessions() as db:
            job = self.fence(db, operation_id, token)
            project = db.get(Project, job.project_id)
            connection = db.get(GithubConnection, job.connection_id)
            project_id, connection_id = project.id, connection.id
            owner, name, upstream = project.owner, project.repo_name, project.upstream_url
            installation_id, snapshot = connection.installation_id, job.network_snapshot
            expected_source = job.source_snapshot or None
            shared_onboarding = (project.onboarding or {}).get("shared_build") is True
            operation = db.get(Operation, operation_id)
            use_shared = (
                shared_onboarding
                or operation.phase == SHARED_BUILD_PHASE
                or (
                    project.page_visibility == "public"
                    and getattr(self.settings, "shared_build_repository", None)
                    and not expected_source
                    and db.scalar(
                        select(OutboxRecord.id).where(OutboxRecord.idempotency_key == operation_id)
                    )
                    is None
                )
            )
            allowed_gitlinks = (
                T3_REFERENCE_GITLINKS
                if project.adapter_id == "t3code"
                and repository_name(upstream) == "pingdotgg/t3code"
                else frozenset()
            )
        if use_shared:
            self.register_shared_build(operation_id, token, snapshot)
            return
        self.stage(operation_id, token, "GITHUB_PREFLIGHT")
        preflight = self.github.preflight(connection_id, owner, snapshot)
        if not preflight["ready"]:
            raise DomainError(
                "CAPABILITY_MISSING", 409, "GitHub 安装缺少建仓、源码、工作流或 Actions 能力"
            )
        client = self.github.client(snapshot)
        user_token = self.github.user_token(connection_id, snapshot)
        app_token = client.installation_token(self.settings)
        self.stage(operation_id, token, "SOURCE_LOCKING")
        source_network = self.github.network_factory(self.sessions, self.vault, snapshot)
        source = self.source_factory(
            self.settings.workspace_root,
            source_network,
            settings=self.settings,
            guard=lambda: self.guard(operation_id, token),
            allowed_gitlinks=allowed_gitlinks,
        )
        self.stage(operation_id, token, "REPOSITORY_RECONCILING")
        with self.sessions() as db:
            outbox = db.scalar(
                select(OutboxRecord).where(OutboxRecord.idempotency_key == operation_id)
            )
            intent = outbox is not None
            external_ref = outbox.external_ref if outbox else None
        self.guard(operation_id, token)
        repository = client.get_repository(owner, name, user_token)
        if repository and not intent:
            raise DomainError("REPOSITORY_CONFLICT", 409, "同名仓库已存在，禁止自动接管")
        if not intent:
            with write_transaction(self.sessions) as db:
                self.fence(db, operation_id, token)
                db.add(
                    OutboxRecord(
                        project_id=project_id,
                        operation_id=operation_id,
                        action_type="CREATE_PRIVATE_REPOSITORY",
                        idempotency_key=operation_id,
                        payload_digest=digest(
                            {"owner": owner, "name": name, "upstream_url": upstream}
                        ),
                    )
                )
        if not repository:
            if external_ref:
                raise DomainError(
                    "SOURCE_CONFLICT", 409, "已绑定的远端仓库丢失，禁止重新创建替代品"
                )
            self.stage(operation_id, token, "REPOSITORY_CREATING")
            try:
                repository = client.create_repository(
                    owner, name, preflight["owner_type"], operation_id, user_token
                )
            except DomainError as exc:
                with write_transaction(self.sessions) as db:
                    self.fence(db, operation_id, token)
                    db.scalar(
                        select(OutboxRecord).where(OutboxRecord.idempotency_key == operation_id)
                    ).state = "UNKNOWN_OUTCOME"
                if exc.code != "REPOSITORY_CONFLICT":
                    raise
                repository = client.get_repository(owner, name, user_token)
                if not repository:
                    raise
        valid_identity = repository.get("full_name", "").casefold() == f"{owner}/{name}".casefold()
        valid_owner = (
            (str(repository.get("id")) == external_ref)
            if external_ref
            else (repository.get("description") == f"L10nFlow operation:{operation_id}")
        )
        if not valid_identity or not valid_owner or not repository.get("private"):
            raise DomainError("SOURCE_CONFLICT", 409, "远端仓库与创建操作绑定不符，禁止接管")
        repo_id = repository["id"]
        with write_transaction(self.sessions) as db:
            self.fence(db, operation_id, token)
            row = db.scalar(
                select(OutboxRecord).where(OutboxRecord.idempotency_key == operation_id)
            )
            row.state, row.external_ref = "CONFIRMED", str(repo_id)
            binding = db.scalar(
                select(RepositoryBinding).where(RepositoryBinding.project_id == project_id)
            )
            if binding and binding.github_repo_id != repo_id:
                raise DomainError("SOURCE_CONFLICT", 409, "仓库 ID 发生变化")
            if not binding:
                db.add(
                    RepositoryBinding(
                        project_id=project_id,
                        github_repo_id=repo_id,
                        owner=owner,
                        name=name,
                        url=f"https://github.com/{owner}/{name}",
                    )
                )
        self.stage(operation_id, token, "INSTALLATION_VERIFYING")
        install_token = client.verify_repository(owner, name, repo_id, installation_id, app_token)
        self.stage(operation_id, token, "SOURCE_LOCKING")
        directory, source_snapshot, source_digest = source.prepare(
            project_id,
            operation_id,
            token,
            upstream,
            expected_source,
            recovery_target=f"https://github.com/{owner}/{name}.git",
            recovery_token=install_token,
        )
        with write_transaction(self.sessions) as db:
            job = self.fence(db, operation_id, token)
            job.source_snapshot = source_snapshot
        self.stage(operation_id, token, "HISTORY_IMPORTING")
        target = f"https://github.com/{owner}/{name}.git"
        refs = source.import_and_verify(directory, target, install_token, source_snapshot)
        self.stage(operation_id, token, "REFS_VERIFYING")
        branch = source_snapshot["head"].removeprefix("refs/heads/")
        self.guard(operation_id, token)
        client.json(
            "PATCH", f"/repos/{owner}/{name}", install_token, body={"default_branch": branch}
        )
        verified = client.get_repository(owner, name, install_token)
        if (
            not verified
            or verified.get("id") != repo_id
            or not verified.get("private")
            or verified.get("default_branch") != branch
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "仓库 HEAD 或私有性未通过最终读回")
        with write_transaction(self.sessions) as db:
            job = self.fence(db, operation_id, token)
            binding = db.scalar(
                select(RepositoryBinding).where(RepositoryBinding.project_id == project_id)
            )
            binding.verified_refs, binding.source_digest = refs, source_digest
            snapshot = job.source_snapshot or {}
            head_ref = snapshot.get("head")
            if head_ref and head_ref in (snapshot.get("refs") or {}):
                binding.head_ref = head_ref
                binding.head_sha = snapshot["refs"][head_ref]
            operation = db.get(Operation, operation_id)
            operation.state, operation.phase, operation.code = "SUCCEEDED", "HISTORY_VERIFIED", ""
            job.lease_expires_at = 0
            project = db.get(Project, project_id)
            if project.onboarding:
                project.enabled = True
                project.row_version += 1
            audit(
                db,
                "controller",
                "REPOSITORY_SETUP_SUCCEEDED",
                operation_id,
                project_id,
                {"repo_id": repo_id, "source_digest": source_digest, "lease_token": token},
            )

    def register_shared_build(self, operation_id, token, snapshot):
        self.stage(operation_id, token, SHARED_BUILD_PHASE)
        with self.sessions() as db:
            job = self.fence(db, operation_id, token)
            project = db.get(Project, job.project_id)
            target = shared_build_target(self.settings, project.slug)
            authorize_shared_target(project, self.settings, target)
            upstream = repository_name(project.upstream_url)
            project_id = project.id
            if project.build_repository is not None and project.build_repository != {
                **asdict(target),
                "installation_verified": True,
            }:
                raise DomainError("SOURCE_CONFLICT", 409, "项目已绑定其他构建仓")
            source_ids = set(
                db.scalars(
                    select(RepositoryBinding.github_repo_id).where(
                        RepositoryBinding.github_repo_id == target.repository_id,
                    )
                )
            )
        client = self.github.client(snapshot)
        source = client.json("GET", f"/repos/{upstream}", None, missing_ok=True)
        if (
            not isinstance(source, dict)
            or source.get("private") is not False
            or str(source.get("full_name", "")).casefold() != upstream
        ):
            raise DomainError("SOURCE_INVALID", 409, "共享构建仓只允许已核验的公开上游")

        def guard():
            with write_transaction(self.sessions) as db:
                job = self.fence(db, operation_id, token)
                job.lease_expires_at = int(time.time()) + self.settings.operation_lease_seconds
                project = db.get(Project, project_id)
                authorize_shared_target(project, self.settings, target)
                if repository_name(project.upstream_url) != upstream:
                    raise DomainError("SOURCE_CONFLICT", 409, "共享构建仓绑定的上游已变化")

        verify_shared_workflows(client, self.settings, target, guard=guard, source_ids=source_ids)
        with write_transaction(self.sessions) as db:
            job = self.fence(db, operation_id, token)
            project = db.get(Project, project_id)
            authorize_shared_target(project, self.settings, target)
            if repository_name(project.upstream_url) != upstream:
                raise DomainError("SOURCE_CONFLICT", 409, "共享构建仓绑定的上游已变化")
            binding = {**asdict(target), "installation_verified": True}
            if project.build_repository is not None and project.build_repository != binding:
                raise DomainError("SOURCE_CONFLICT", 409, "项目已绑定其他构建仓")
            # The first snapshot creates the branch. Do not seed it with a workflow commit.
            project.build_repository = binding
            if project.onboarding:
                project.enabled = True
            project.row_version += 1
            operation = db.get(Operation, operation_id)
            operation.state, operation.phase, operation.code = "SUCCEEDED", "BUILD_BRANCH_BOUND", ""
            job.lease_expires_at = 0
            audit(
                db,
                "controller",
                "SHARED_BUILD_BRANCH_BOUND",
                operation_id,
                project_id,
                {"repo_id": target.repository_id, "branch": target.branch, "lease_token": token},
            )

    def fail(self, operation_id, token, error):
        with write_transaction(self.sessions) as db:
            job = db.get(RepositoryJob, operation_id)
            if not job or job.lease_token != token or job.lease_expires_at <= int(time.time()):
                audit(
                    db,
                    "controller",
                    "LATE_REPOSITORY_RESULT_IGNORED",
                    operation_id,
                    job.project_id if job else None,
                    {"lease_token": token, "code": error.code},
                )
                return
            operation = db.get(Operation, operation_id)
            if error.code in {
                "SOURCE_CONFLICT",
                "REPOSITORY_CONFLICT",
                "SOURCE_INVALID",
                "SOURCE_LIMIT_EXCEEDED",
                "INTERNAL_ERROR",
            }:
                state = "FAILED"
            elif error.code in {
                "CAPABILITY_MISSING",
                "CREDENTIAL_REVOKED",
                "GITHUB_CONFIG_INVALID",
                "SECRETS_UNAVAILABLE",
            }:
                state = "CONFIG_BLOCKED"
            elif error.code == "CREDENTIAL_REFRESHING":
                state = "WAITING_RESOURCE"
            else:
                state = "WAITING_NETWORK" if error.retryable else "CONFIG_BLOCKED"
            operation.state, operation.code = state, error.code
            job.lease_expires_at = 0
            job.next_retry_at = int(time.time()) + max(
                min(
                    self.settings.operation_retry_max_seconds,
                    2 ** min(job.attempts, self.settings.operation_retry_max_exponent),
                ),
                error.retry_after or 0,
            )
            if state == "CONFIG_BLOCKED":
                job.next_retry_at = (
                    int(time.time()) + self.settings.operation_config_blocked_retry_seconds
                )
            audit(
                db,
                "controller",
                "REPOSITORY_ATTEMPT_FAILED",
                operation_id,
                job.project_id,
                {
                    "code": error.code,
                    "state": state,
                    "lease_token": token,
                    "next_retry_at": job.next_retry_at,
                },
            )

    def tick(self, maximum=None):
        maximum = self.settings.controller_batch_size if maximum is None else maximum
        now = int(time.time())
        with self.sessions() as db:
            ids = list(
                db.scalars(
                    select(RepositoryJob.operation_id)
                    .join(Operation, Operation.id == RepositoryJob.operation_id)
                    .where(
                        Operation.state.in_(
                            [
                                "PENDING",
                                "RUNNING",
                                "WAITING_NETWORK",
                                "WAITING_RESOURCE",
                                "CONFIG_BLOCKED",
                            ]
                        ),
                        RepositoryJob.next_retry_at <= now,
                        RepositoryJob.lease_expires_at <= now,
                        RepositoryJob.request_cancelled.is_(False),
                    )
                    .limit(maximum)
                )
            )
        return sum(self.step(identity) for identity in ids)
