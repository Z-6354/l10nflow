"""Durable localization runs: extract, translate and write back, resumable per step."""

import io
import shutil
import subprocess
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from l10n_platform.application import source_workspace
from l10n_platform.application.candidate_commit import write_candidate
from l10n_platform.application.cleanup import cleanup_run_workspace
from l10n_platform.application.config_service import effective_config
from l10n_platform.application.onboarding import pending_initial_release
from l10n_platform.application.translation_service import TranslationService
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.failure import UnexpectedBatches, safe_failure
from l10n_platform.release import versioning, windows_download
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import (
    Artifact,
    BuildJob,
    ChannelHead,
    Operation,
    Project,
    Release,
    RepositoryBinding,
    RepositoryJob,
    Run,
    RunStep,
    TranslationJob,
)
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation import generic_catalog, selector
from l10n_platform.translation.extractor import MissingExtractor

STEPS = ("EXTRACT", "TRANSLATE", "WRITE")
ACTIVE = {"PENDING", "RUNNING", "WAITING_RESOURCE", "WAITING_NETWORK", "CONFIG_BLOCKED"}
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}
BLOCKING = {
    "CAPABILITY_MISSING",
    "CONFIG_BLOCKED",
    "CONFIG_INVALID",
    "CREDENTIAL_REVOKED",
    "WINDOWS_BUILD_REPOSITORY_ACCESS",
    "WINDOWS_RULESETS_UNAVAILABLE",
}
TERMINAL_CODES = {"QUALITY_BLOCKED", "SOURCE_INVALID", "SOURCE_CONFLICT", "ARTIFACT_MISMATCH"}


class RunDeferred(Exception):
    def __init__(self, state, code, retry_after=None):
        self.state, self.code, self.retry_after = state, code, retry_after
        super().__init__(code)


class LeaseLost(Exception):
    pass


class RunService:
    def __init__(
        self,
        sessions,
        vault,
        settings,
        *,
        extractor=None,
        translation_service=None,
        release_source=None,
        candidate_delivery=None,
        scheduled_windows=None,
        hosted_builds=None,
        deploy_service=None,
        preview_build=None,
        artifact_store=None,
        platform_releases=None,
    ):
        self.sessions, self.settings = sessions, settings
        self.extractor = extractor or MissingExtractor()
        self.release_source = release_source
        self.candidate_delivery = candidate_delivery
        self.scheduled_windows = scheduled_windows
        self.hosted_builds = hosted_builds or {}
        self.deploy_service = deploy_service
        self.preview_build = preview_build
        self.artifact_store = artifact_store
        self.platform_releases = platform_releases
        self.translation_service = translation_service or TranslationService(
            sessions, vault, settings
        )

    # -- enqueue / claim -------------------------------------------------

    def enqueue(
        self,
        db,
        actor,
        project_id,
        pool_id,
        locale="zh-CN",
        *,
        upstream_release=None,
        platform=None,
    ):
        project = db.get(Project, project_id)
        if project is None:
            raise DomainError("NOT_FOUND", 404, "项目不存在")
        binding = db.scalar(
            select(RepositoryBinding).where(
                RepositoryBinding.project_id == project_id,
                RepositoryBinding.role == "source",
            )
        )
        if binding is None or not binding.verified_refs:
            raise DomainError("CAPABILITY_MISSING", 409, "尚未完成建仓，无法开始本地化")
        if upstream_release is not None and upstream_release.project_id != project_id:
            raise DomainError("SOURCE_CONFLICT", 409, "发行来源不属于此项目")
        initial = pending_initial_release(db, project)
        if initial is not None and (
            upstream_release is None
            or upstream_release.github_release_id != initial.github_release_id
        ):
            raise DomainError("OPERATION_RUNNING", 409, "首轮本地化正在等待探测提交派发")
        head = (
            upstream_release.commit_sha
            if upstream_release is not None
            else self._locked_head(db, project_id, binding)
        )
        if head is None:
            raise DomainError("CAPABILITY_MISSING", 409, "来源锁缺少已核验的默认分支提交")
        pool, _ = selector.pool_revision(db, pool_id)
        if pool.project_id not in (None, project_id):
            raise DomainError("CONFIG_INVALID", 422, "资源池不属于此项目")
        if platform is not None and (upstream_release is None or platform not in project.platforms):
            raise DomainError("CONFIG_INVALID", 422, "调度平台未在项目中启用")
        platforms = [platform] if platform is not None else list(project.platforms)
        active = db.scalars(select(Run).where(Run.project_id == project_id, Run.state.in_(ACTIVE)))
        if any(
            platform is None or other.spec.get("scheduled_platform") in (None, platform)
            for other in active
        ):
            raise DomainError("OPERATION_RUNNING", 409, "已有重叠的本地化运行正在进行")
        now = int(time.time())
        steps = (*STEPS, "COMMIT") if upstream_release is not None else STEPS
        policy = effective_config(db, project_id)["schedule"]["content"] or {}
        execution = policy.get("build_execution", "cloud")
        onboarding = project.onboarding or {}
        if (
            upstream_release is not None
            and onboarding
            and (not onboarding.get("public_builds") or upstream_release.github_release_id < 0)
        ):
            steps = (*steps, "PUBLISH_CATALOG")
        elif upstream_release is not None:
            if "windows" in platforms:
                steps = (
                    (*steps, "WINDOWS_BUILD", "PUBLISH")
                    if execution == "cloud"
                    else (*steps, "WINDOWS_LOCAL_BUILD")
                )
            if execution == "cloud" and platform in ("linux", "web"):
                steps = (*steps, f"{platform.upper()}_BUILD", "PUBLISH")
                if platform == "web" and (
                    not onboarding or self.settings.web_autodeploy_project_id == project_id
                ):
                    steps = (*steps, "WEB_DEPLOY")
            if "android" in platforms:
                steps = (*steps, "ANDROID_BUILD")
                if project.page_visibility == "public":
                    steps = (*steps, "PUBLISH")
        run = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="PENDING",
            phase="QUEUED",
            spec={
                "pool_id": pool_id,
                **(
                    {"generic_paths": onboarding["catalogs"]}
                    if project.adapter_id == "generic"
                    else {}
                ),
                "build_execution": execution,
                "locale": locale,
                "platforms": platforms,
                **({"scheduled_platform": platform} if platform is not None else {}),
                "steps": list(steps),
                "source_head": head,
                "source_digest": (
                    digest({"head": head, "repository": upstream_release.repository})
                    if upstream_release is not None
                    else binding.source_digest or digest({"head": head})
                ),
                **(
                    {"upstream_release_id": upstream_release.github_release_id}
                    if upstream_release is not None
                    else {}
                ),
            },
            attempts=0,
            lease_token=0,
            lease_expires_at=0,
            next_retry_at=0,
            created_by=actor.id,
            created_at=now,
            updated_at=now,
        )
        db.add(run)
        db.flush()
        for position, name in enumerate(steps, start=1):
            db.add(
                RunStep(
                    run_id=run.id,
                    project_id=project_id,
                    name=name,
                    position=position,
                    state="PENDING",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
        audit(
            db,
            actor.id,
            "LOCALIZATION_RUN_QUEUED",
            run.id,
            project_id,
            {"pool_id": pool_id, "locale": locale, "platforms": list(project.platforms)},
        )
        db.flush()
        return run

    @staticmethod
    def _locked_head(db, project_id, binding):
        verified = {value for value in (binding.verified_refs or {}).values()}
        if binding.head_sha and binding.head_sha in verified:
            return binding.head_sha
        job = db.scalar(
            select(RepositoryJob)
            .join(Operation, Operation.id == RepositoryJob.operation_id)
            .where(
                Operation.project_id == project_id,
                Operation.state == "SUCCEEDED",
            )
            .order_by(Operation.created_at.desc())
        )
        snapshot = (job.source_snapshot or {}) if job else {}
        head_ref = snapshot.get("head")
        refs = snapshot.get("refs") or {}
        head = refs.get(head_ref) if head_ref else None
        return head if head in verified else None

    def claim(self, maximum=4, now=None):
        now = int(now if now is not None else time.time())
        claimed = []
        with write_transaction(self.sessions) as db:
            other = aliased(Run)
            in_flight = (
                select(func.count())
                .where(
                    other.project_id == Run.project_id,
                    other.state == "RUNNING",
                    other.lease_expires_at > now,
                )
                .correlate(Run)
                .scalar_subquery()
            )
            for _ in range(maximum):
                run = db.scalar(
                    select(Run)
                    .where(
                        Run.state.in_(ACTIVE),
                        Run.next_retry_at <= now,
                        Run.lease_expires_at <= now,
                        in_flight < self.settings.runner_project_concurrency,
                    )
                    .order_by(in_flight, Run.updated_at, Run.created_at, Run.id)
                    .limit(1)
                )
                if run is None:
                    break
                run.state, run.phase = "RUNNING", "CLAIMED"
                run.lease_token += 1
                run.lease_expires_at = now + self.settings.run_lease_seconds
                run.attempts += 1
                run.updated_at = now
                claimed.append((run.id, run.lease_token))
                db.flush()
        return claimed

    def tick(self, maximum=4):
        processed = 0
        for _ in range(maximum):
            claimed = self.claim(1)
            if not claimed:
                break
            run_id, token = claimed[0]
            try:
                self.execute(run_id, token)
            except LeaseLost:
                continue
            processed += 1
        return processed

    # -- execution -------------------------------------------------------

    def execute(self, run_id, token):
        with self.sessions() as db:
            run = db.get(Run, run_id)
            if run is None or run.lease_token != token:
                return
            spec = dict(run.spec or {})
            steps = list(
                db.scalars(
                    select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.position)
                )
            )
        with self._lease(run_id, token):
            try:
                for step in steps:
                    if step.state == "SUCCEEDED":
                        continue
                    self._begin_step(run_id, token, step.id, step.name)
                    if step.name == "EXTRACT":
                        result = self._extract(run_id, spec, token)
                    elif step.name == "TRANSLATE":
                        result = self._translate(run_id, spec, token)
                    elif step.name == "WRITE":
                        result = self._write(run_id, spec, token)
                    elif step.name == "COMMIT":
                        result = self._commit(run_id, token)
                    elif step.name == "ANDROID_BUILD":
                        result = (
                            self._actions_build(run_id, token, "android")
                            if spec.get("build_execution", "cloud") == "cloud"
                            and "android" in self.hosted_builds
                            else self._preview("android", run_id, token)
                        )
                    elif step.name == "WINDOWS_LOCAL_BUILD":
                        result = self._preview("windows", run_id, token)
                    elif step.name == "WINDOWS_BUILD":
                        result = self._windows_build(run_id, token)
                    elif step.name in {"WEB_BUILD", "LINUX_BUILD"}:
                        result = self._actions_build(run_id, token, step.name.split("_")[0].lower())
                    elif step.name == "PUBLISH":
                        platform = spec.get("scheduled_platform")
                        result = (
                            self._publish_android(run_id, token)
                            if platform == "android"
                            else self._publish_windows(
                                run_id,
                                token,
                                platform=platform if platform in {"web", "linux"} else "windows",
                            )
                        )
                    elif step.name == "PUBLISH_CATALOG":
                        result = self._publish_catalog(run_id, token)
                    elif step.name == "WEB_DEPLOY":
                        result = self._deploy_web(run_id, token)
                    else:
                        raise DomainError("CONFIG_INVALID", 422, "未知的运行步骤")
                    self._complete_step(run_id, token, step.id, result)
                self._complete_run(run_id, token)
            except LeaseLost:
                raise
            except RunDeferred as deferred:
                self._defer(run_id, token, deferred)
            except DomainError as error:
                self._fail(run_id, token, error.code, error.retryable, error.retry_after)
            except Exception as error:
                try:
                    diagnostic = (
                        error.diagnostic()
                        if isinstance(error, UnexpectedBatches)
                        else safe_failure(error)
                    )
                except Exception:
                    # Diagnostics are best effort. Always persist the original run failure.
                    diagnostic = {
                        "type": "INTERNAL_ERROR",
                        "message": "Failure diagnostic unavailable",
                    }
                self._fail(run_id, token, "INTERNAL_ERROR", False, None, diagnostic=diagnostic)

    def _extract(self, run_id, spec, token):
        head = spec.get("source_head")
        if not isinstance(head, str) or not source_workspace.SHA.fullmatch(head):
            raise DomainError("SOURCE_INVALID", 409, "运行缺少锁定的来源提交")
        with self.sessions() as db:
            project = db.get(Project, self._project_of(db, run_id))
            platforms = list(spec.get("platforms") or project.platforms)
            source_digest = spec.get("source_digest") or digest({"head": head})

        def materialize(mirror):
            return source_workspace.materialize(
                mirror,
                head,
                self.settings.workspace_root / project.id / "sources",
                timeout=self.settings.git_timeout_seconds,
                paths=spec.get("generic_paths") or self.settings.extractor_source_path_list(),
            )

        if "upstream_release_id" in spec:
            if self.release_source is None:
                raise DomainError("CAPABILITY_MISSING", 409, "发行源码拉取器尚未配置")
            if self.settings.github_incremental_mode and hasattr(
                self.release_source, "incremental_root"
            ):
                root = self.release_source.incremental_root(
                    project.id,
                    spec["upstream_release_id"],
                    head,
                    spec.get("generic_paths") or self.settings.extractor_source_path_list(),
                    self._guard(run_id, token),
                )
            else:
                root = None

            def guard():
                with self.sessions() as db:
                    self._fence(db, run_id, token)

            if root is None:
                with self.release_source.open(
                    project.id, spec["upstream_release_id"], head, guard
                ) as mirror:
                    root = materialize(mirror)
        else:
            root = materialize(
                source_workspace.find_mirror(self.settings.workspace_root, project.id, head)
            )
        units = (
            generic_catalog.extract(root, spec["generic_paths"])
            if "generic_paths" in spec
            else self.extractor.extract(
                root,
                source_digest,
                platforms,
                adapter_revision=self.settings.extractor_revision,
            )
        )
        prepared = self.translation_service.prepare(
            project.id,
            units,
            self.settings.extractor_revision,
            source_lock_id=head,
            guard=self._guard(run_id, token),
        )
        return {
            "snapshot_id": prepared["snapshot_id"],
            "digest": prepared["digest"],
            "units": len(prepared["unit_ids"]),
            "source_head": head,
            "source_digest": source_digest,
        }

    def _translate(self, run_id, spec, token):
        snapshot_id = self._step_result(run_id, "EXTRACT")["snapshot_id"]
        project_id = self._project(run_id)
        result = self.translation_service.translate(
            project_id,
            spec["pool_id"],
            locale=spec.get("locale", "zh-CN"),
            snapshot_id=snapshot_id,
            run_id=run_id,
            capture_accepted="upstream_release_id" in spec,
            guard=self._guard(run_id, token),
        )
        state = result.get("state")
        if state in ("SUCCEEDED", "NO_CHANGE"):
            return result
        if state == "WAITING_RESOURCE":
            raise RunDeferred(
                "WAITING_RESOURCE",
                result.get("reason") or "NO_AVAILABLE_RESOURCE",
                result.get("retry_after"),
            )
        if state == "QUALITY_BLOCKED":
            raise DomainError("QUALITY_BLOCKED", 409, "译文未通过质量验收")
        raise DomainError("TRANSLATION_FAILED", 409, "翻译未能完成")

    def _write(self, run_id, spec, token):
        snapshot_id = self._step_result(run_id, "EXTRACT")["snapshot_id"]
        project_id = self._project(run_id)
        if "upstream_release_id" in spec:
            with write_transaction(self.sessions) as db:
                run = self._fence(db, run_id, token)
                frozen = run.spec.get("frozen_catalogs")
                if frozen is None:
                    frozen = self.translation_service.freeze_candidate_catalogs(
                        db,
                        project_id,
                        snapshot_id,
                        spec["source_head"],
                        spec["locale"],
                        run.spec.get("accepted_inputs"),
                        **(
                            {"allowed_paths": spec["generic_paths"]}
                            if "generic_paths" in spec
                            else {}
                        ),
                    )
                    run.spec = {**run.spec, "frozen_catalogs": frozen}
                return {
                    "snapshot_id": snapshot_id,
                    "catalog_count": len(frozen),
                    "entries": sum(len(catalog) for catalog in frozen.values()),
                    "digest": digest(frozen),
                }
        files, skipped = {}, []
        for platform in spec.get("platforms") or []:
            try:
                files[platform] = self.translation_service.write_files(
                    project_id,
                    platform,
                    locale=spec.get("locale", "zh-CN"),
                    snapshot_id=snapshot_id,
                    guard=self._guard(run_id, token),
                )
            except DomainError as error:
                if error.code == "NOT_FOUND":
                    skipped.append(platform)
                    continue
                raise
        if skipped:
            raise DomainError(
                "SOURCE_INVALID",
                409,
                f"请求平台没有可写回译文: {', '.join(sorted(skipped))}",
            )
        return {"files": files, "skipped": []}

    def _commit(self, run_id, token):
        if self.release_source is None:
            raise DomainError("CAPABILITY_MISSING", 409, "发行源码拉取器尚未配置")
        with self.sessions() as db:
            run = self._fence(db, run_id, token)
            spec, project_id, timestamp = run.spec, run.project_id, run.created_at
        frozen = spec.get("frozen_catalogs")
        if not frozen or digest(frozen) != self._step_result(run_id, "WRITE")["digest"]:
            raise DomainError("SOURCE_CONFLICT", 409, "发行译文快照摘要不一致")

        def guard():
            with self.sessions() as db:
                self._fence(db, run_id, token)

        head = spec["source_head"]
        rendered = {} if "PUBLISH_CATALOG" in spec["steps"] else None
        if self.settings.github_incremental_mode and hasattr(
            self.release_source, "incremental_root"
        ):
            with TemporaryDirectory(
                prefix="incremental-commit-", dir=self.settings.workspace_root
            ) as temporary:
                root = self.release_source.incremental_root(
                    project_id,
                    spec["upstream_release_id"],
                    head,
                    spec.get("generic_paths") or self.settings.extractor_source_path_list(),
                    guard,
                )
                repo = Path(temporary)
                shutil.copytree(root, repo, dirs_exist_ok=True)
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=L10nFlow",
                        "-c",
                        "user.email=l10nflow@example.invalid",
                        "commit",
                        "-qm",
                        "source",
                    ],
                    cwd=repo,
                    check=True,
                )
                candidate = write_candidate(
                    repo,
                    subprocess.check_output(
                        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
                    ).strip(),
                    frozen,
                    timestamp,
                    guard=guard,
                    generic="generic_paths" in spec,
                    rendered=rendered,
                    strip_workflows="build_execution" in spec
                    or "WINDOWS_BUILD" in spec.get("steps", ()),
                )
                delivery = (
                    self.candidate_delivery.push(project_id, run_id, repo, candidate, guard)
                    if self.candidate_delivery is not None
                    else {}
                )
        else:
            with self.release_source.open(
                project_id, spec["upstream_release_id"], head, guard
            ) as repo:
                candidate = write_candidate(
                    repo,
                    head,
                    frozen,
                    timestamp,
                    guard=guard,
                    generic="generic_paths" in spec,
                    rendered=rendered,
                    strip_workflows="build_execution" in spec
                    or "WINDOWS_BUILD" in spec.get("steps", ()),
                )
                delivery = (
                    self.candidate_delivery.push(project_id, run_id, repo, candidate, guard)
                    if self.candidate_delivery is not None
                    else {}
                )
        return {
            **delivery,
            "candidate_sha": delivery.get("candidate_sha", candidate),
            "source_head": head,
            **({"_rendered_catalogs": rendered} if rendered is not None else {}),
        }

    def _publish_catalog(self, run_id, token):
        if self.artifact_store is None or self.candidate_delivery is None:
            raise DomainError("CAPABILITY_MISSING", 409, "语言包发布服务未配置")
        commit = self._step_result(run_id, "COMMIT")
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            self.candidate_delivery.authorize_receipt(
                db, run.project_id, tuple(run.spec["candidate_destination"])
            )
            saved = run.spec.get("catalog_release")
            if saved is None:
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for path, content in run.spec["rendered_catalogs"].items():
                        archive.writestr(path, content)
                release = versioning.reserve(db, run.project_id, "legacy")
                release.source_sha = run.spec["source_head"]
                artifact = self.artifact_store.put(
                    db,
                    run.project_id,
                    buffer.getvalue(),
                    "language_pack_zip",
                    release_id=release.id,
                    candidate_sha=commit["candidate_sha"],
                )
                release.release_lock = {
                    "delivery_intent": "catalog_website",
                    "hosted_download": {
                        "artifact_id": artifact.id,
                        "sha256": artifact.sha256,
                        "kind": artifact.kind,
                        "candidate_sha": artifact.candidate_sha,
                        "name": "locales-zh-CN.zip",
                    },
                }
                saved = {"version": release.version, "artifact_id": artifact.id}
                run.spec = {**run.spec, "catalog_release": saved}
            else:
                release = versioning.require(db, run.project_id, saved["version"], "legacy")
            policy = effective_config(db, run.project_id)["schedule"]["content"] or {}
            project = db.get(Project, run.project_id)
            if release.state != "PUBLISHED" and (
                project.page_visibility != "public"
                or policy.get("release_publish_mode") == "manual"
            ):
                return {**saved, "state": "AWAITING_APPROVAL"}
            windows_download.publish(
                db,
                release,
                [saved["artifact_id"]],
                actor="runner",
                retention_count=self.settings.release_retention_count,
            )
            return {**saved, "state": "PUBLISHED"}

    def _preview(self, platform, run_id, token):
        if self.preview_build is None:
            raise DomainError("CONFIG_BLOCKED", 409, "构建执行器未配置")
        result = self.preview_build.tick(
            platform,
            run_id,
            fence=lambda db: self._fence(db, run_id, token),
            frozen_digest=self._step_result(run_id, "WRITE")["digest"],
        )
        if result["state"] == "WAITING":
            raise RunDeferred("WAITING_RESOURCE", "KAGGLE_BUILD_PENDING", 90)
        if result["state"] != "VERIFIED":
            raise DomainError("BUILD_INVALID", 409, "构建失败")
        return result

    def _windows_build(self, run_id, token):
        return self._actions_build(run_id, token, "windows")

    def _actions_build(self, run_id, token, platform):
        service = (
            self.scheduled_windows if platform == "windows" else self.hosted_builds.get(platform)
        )
        if service is None:
            raise DomainError("CAPABILITY_MISSING", 409, "独立 Actions 构建仓尚未配置")
        result = service.tick(
            run_id,
            fence=lambda db: self._fence(db, run_id, token),
            commit=self._step_result(run_id, "COMMIT"),
            frozen_digest=self._step_result(run_id, "WRITE")["digest"],
        )
        if result["state"] == "WAITING":
            raise RunDeferred("WAITING_RESOURCE", f"{platform.upper()}_BUILD_PENDING", 60)
        if result["state"] != "VERIFIED":
            raise DomainError("BUILD_INVALID", 409, "Windows 构建未成功")
        return result

    def _publish_windows(self, run_id, token, *, platform="windows"):
        built = self._step_result(run_id, f"{platform.upper()}_BUILD")
        if self.candidate_delivery is None:
            raise DomainError("CAPABILITY_MISSING", 409, "Windows 发布授权尚未配置")
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            self.candidate_delivery.authorize_receipt(
                db, run.project_id, tuple(run.spec.get("candidate_destination") or ())
            )
            release, artifact = windows_download.stage(db, run, built, platform=platform)
            policy = effective_config(db, run.project_id)["schedule"]["content"] or {}
            if (
                policy.get("release_publish_mode", "automatic") == "manual"
                and release.state != "PUBLISHED"
            ):
                return {
                    "state": "AWAITING_APPROVAL",
                    "version": release.version,
                    "artifact_id": artifact.id,
                }
            windows_download.publish(
                db,
                release,
                [artifact.id],
                actor="runner",
                retention_count=self.settings.release_retention_count,
            )
            return {"state": "PUBLISHED", "version": release.version, "artifact_id": artifact.id}

    def _publish_android(self, run_id, token):
        if self.platform_releases is None:
            raise DomainError("CAPABILITY_MISSING", 409, "Android 渠道发布服务尚未配置")
        built = self._step_result(run_id, "ANDROID_BUILD")
        built_artifacts = built.get("artifacts") or []
        built_artifact_id = built.get("artifact_id") or (
            built_artifacts[0].get("artifact_id") if len(built_artifacts) == 1 else None
        )
        manual = False
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            project = db.get(Project, run.project_id)
            checkpoint = dict(run.spec.get("android_publish") or {})
            if checkpoint:
                release = versioning.require(db, project.id, checkpoint["version"], "android")
                artifact = db.get(Artifact, checkpoint["artifact_id"])
                if artifact is None or artifact.release_id != release.id:
                    raise DomainError("ARTIFACT_MISMATCH", 409, "Android 发布检查点不一致")
            else:
                artifact = db.get(Artifact, built_artifact_id)
                if (
                    artifact is None
                    or artifact.project_id != project.id
                    or artifact.release_id is None
                ):
                    raise DomainError("ARTIFACT_MISMATCH", 409, "Android 构建制品回执不一致")
                release = db.get(Release, artifact.release_id)
                if release is None or release.platform != "android":
                    raise DomainError("ARTIFACT_MISMATCH", 409, "Android 构建发行不一致")
                release.source_sha = artifact.candidate_sha or run.spec["source_head"]
                release.release_lock = {
                    "delivery_intent": "android_website",
                    "hosted_download": {
                        "artifact_id": artifact.id,
                        "sha256": artifact.sha256,
                        "kind": artifact.kind,
                        "candidate_sha": artifact.candidate_sha,
                        "name": "app-release.apk",
                    },
                    "artifact_ids": [artifact.id],
                }
                checkpoint = {"version": release.version, "artifact_id": artifact.id}
                run.spec = {**run.spec, "android_publish": checkpoint}
            if project.page_visibility != "public":
                raise DomainError("CONFIG_BLOCKED", 409, "请先公开客户项目页")
            policy = effective_config(db, project.id)["schedule"]["content"] or {}
            manual = (
                policy.get("release_publish_mode", "automatic") == "manual"
                and release.state != "PUBLISHED"
            )
            if release.state == "RESERVED":
                artifact.stage = "final"
            if release.state == "RESERVED" and not manual:
                artifact.visibility = "public"
                release.state, release.published_at = "PUBLISHED", int(time.time())
            if release.state == "RESERVED":
                return_result = {
                    "state": "AWAITING_APPROVAL",
                    "version": release.version,
                    "artifact_id": artifact.id,
                }
            elif release.state == "PUBLISHED":
                artifact.visibility = "public"
                head = db.get(ChannelHead, (project.id, "android", "arm64-v8a", "stable"))
                saved_manifest = (run.spec.get("android_publish") or {}).get("manifest")
                if saved_manifest:
                    outcome = {"manifest": saved_manifest}
                else:
                    outcome = self.platform_releases.publish_in_transaction(
                        db,
                        project.id,
                        release.version,
                        "android",
                        "arm64-v8a",
                        "stable",
                        artifact.id,
                        {},
                        head.sequence if head else 0,
                    )
                    run.spec = {
                        **run.spec,
                        "android_publish": {
                            **(run.spec.get("android_publish") or {}),
                            "manifest": outcome["manifest"],
                            "state": "PUBLISHED",
                        },
                    }
                return_result = {
                    "state": "PUBLISHED",
                    "version": release.version,
                    "artifact_id": artifact.id,
                    "manifest": outcome["manifest"],
                }
            else:
                raise DomainError("PRECONDITION_FAILED", 409, "Android 发行状态无效")
        if manual:
            raise RunDeferred("WAITING_RESOURCE", "ANDROID_APPROVAL_PENDING", 60)
        return return_result

    def _deploy_web(self, run_id, token):
        published = self._step_result(run_id, "PUBLISH")
        project_id = self._project(run_id)
        if self.deploy_service is None or self.settings.web_autodeploy_project_id != project_id:
            raise DomainError("CONFIG_BLOCKED", 409, "尚未配置此项目的 Web 自动部署目标")

        def authorize(db):
            run = self._fence(db, run_id, token)
            self.candidate_delivery.authorize_receipt(
                db, project_id, tuple(run.spec["candidate_destination"])
            )
            project = db.get(Project, project_id)
            if project.page_visibility != "public":
                raise DomainError("CONFIG_BLOCKED", 409, "请先公开客户项目页")

        with self.sessions() as db:
            authorize(db)
            release = versioning.require(db, project_id, published["version"], "web")
            if release.state == "RESERVED":
                raise RunDeferred("WAITING_RESOURCE", "WEB_APPROVAL_PENDING", 60)
        row = self.deploy_service.deploy(
            project_id,
            published["version"],
            published["artifact_id"],
            authorize=authorize,
            operation_id=run_id,
        )
        return {"state": row.state, "deployment_id": row.id, "version": published["version"]}

    # -- state transitions ----------------------------------------------

    def _project_of(self, db, run_id):
        run = db.get(Run, run_id)
        if run is None:
            raise DomainError("NOT_FOUND", 404, "运行不存在")
        return run.project_id

    def _project(self, run_id):
        with self.sessions() as db:
            return self._project_of(db, run_id)

    def _step_result(self, run_id, name):
        with self.sessions() as db:
            row = db.scalar(select(RunStep).where(RunStep.run_id == run_id, RunStep.name == name))
            if row is None or row.state != "SUCCEEDED" or not row.result:
                raise DomainError("PRECONDITION_FAILED", 409, "运行步骤尚未完成")
            return dict(row.result)

    def _fence(self, db, run_id, token):
        run = db.get(Run, run_id, populate_existing=True)
        if run is None or run.lease_token != token or run.lease_expires_at <= int(time.time()):
            raise LeaseLost
        return run

    def _guard(self, run_id, token):
        """Commit-point ownership check; runs inside the writer's own transaction."""

        def check(db):
            run = db.get(Run, run_id, populate_existing=True)
            if run is None or run.lease_token != token or run.lease_expires_at <= int(time.time()):
                raise DomainError("RUN_CANCELLED", 409, "运行已取消或租约已失效")

        return check

    @contextmanager
    def _lease(self, run_id, token):
        stop = threading.Event()
        interval = max(1, self.settings.run_lease_seconds // 3)

        def beat():
            while not stop.wait(interval):
                try:
                    with write_transaction(self.sessions) as db:
                        # Read the clock after acquiring the write lock; waiting for
                        # the lock may cross the previous expiry point.
                        now = int(time.time())
                        run = db.get(Run, run_id, populate_existing=True)
                        if (
                            run is None
                            or run.lease_token != token
                            or run.state != "RUNNING"
                            or run.lease_expires_at <= now
                        ):
                            return
                        run.lease_expires_at = now + self.settings.run_lease_seconds
                        run.updated_at = now
                except Exception:
                    return

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=2)

    def _begin_step(self, run_id, token, step_id, name):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            step = db.get(RunStep, step_id)
            if step is None:
                raise LeaseLost
            step.state, step.attempts = "RUNNING", step.attempts + 1
            step.error_code = None
            step.started_at = step.started_at or now
            step.updated_at = now
            run.phase, run.updated_at = name, now

    def _complete_step(self, run_id, token, step_id, result):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            step = db.get(RunStep, step_id)
            if step is None:
                raise LeaseLost
            if step.name == "TRANSLATE" and "upstream_release_id" in run.spec:
                result = dict(result)
                accepted = result.pop("accepted_inputs", None)
                if accepted is None:
                    raise DomainError("QUALITY_BLOCKED", 409, "翻译运行未提供本轮验收的译文集合")
                run.spec = {**run.spec, "accepted_inputs": accepted}
            if step.name == "COMMIT" and self.candidate_delivery is not None:
                result = dict(result)
                destination = result.pop("_delivery_destination", None)
                self.candidate_delivery.authorize_receipt(db, run.project_id, destination)
                rendered = result.pop("_rendered_catalogs", None)
                if rendered is not None:
                    run.spec = {**run.spec, "rendered_catalogs": rendered}
                if {"WINDOWS_BUILD", "WEB_BUILD", "LINUX_BUILD", "PUBLISH_CATALOG"}.intersection(
                    run.spec.get("steps", ())
                ):
                    run.spec = {**run.spec, "candidate_destination": destination}
            step.state, step.result = "SUCCEEDED", result
            step.finished_at, step.updated_at = now, now

    def _complete_run(self, run_id, token):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            run.state, run.phase, run.error_code = "SUCCEEDED", "DONE", None
            run.result = {"steps": list(run.spec.get("steps", STEPS))}
            run.lease_expires_at, run.next_retry_at = 0, 0
            run.updated_at = now
            cleanup_run_workspace(db, self.settings, run)
            audit(db, "runner", "LOCALIZATION_RUN_SUCCEEDED", run_id, run.project_id, {})

    def _running_step(self, db, run_id):
        return db.scalar(
            select(RunStep)
            .where(RunStep.run_id == run_id, RunStep.state == "RUNNING")
            .order_by(RunStep.position)
        )

    def _defer(self, run_id, token, deferred):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            step = self._running_step(db, run_id)
            if step is not None:
                step.state, step.error_code = "PENDING", deferred.code
                step.updated_at = now
            run.state, run.error_code, run.phase = deferred.state, deferred.code, "WAITING"
            run.lease_expires_at = 0
            run.next_retry_at = now + max(30, int(deferred.retry_after or 300))
            run.updated_at = now

    def _fail(self, run_id, token, code, retryable, retry_after, *, diagnostic=None):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            step = self._running_step(db, run_id)
            if step is not None:
                step.state, step.error_code = "FAILED", code
                step.finished_at, step.updated_at = now, now
            if code in BLOCKING:
                state, delay = "CONFIG_BLOCKED", 300
            elif code in TERMINAL_CODES:
                state, delay = "FAILED", 0
            elif retryable:
                state, delay = "WAITING_NETWORK", max(60, int(retry_after or 60))
            else:
                state, delay = "FAILED", 0
            run.state, run.error_code, run.phase = (
                state,
                code,
                "FAILED" if delay == 0 else "WAITING",
            )
            run.lease_expires_at = 0
            run.next_retry_at = now + delay
            run.updated_at = now
            if state == "FAILED":
                self._finish_windows_job(db, run, "FAILED", code, now)
                cleanup_run_workspace(db, self.settings, run)
            audit(
                db,
                "runner",
                "LOCALIZATION_RUN_FAILED",
                run_id,
                run.project_id,
                {
                    "code": code,
                    "state": state,
                    **(
                        {"step": step.name if step else None, "diagnostic": diagnostic}
                        if diagnostic
                        else {}
                    ),
                },
            )

    @staticmethod
    def _finish_windows_job(db, run, state, code, now):
        platform = (run.spec or {}).get("scheduled_platform")
        key = f"{platform}_build" if platform in {"web", "linux"} else "windows_build"
        checkpoint = (run.spec or {}).get(key) or {}
        job_id = checkpoint.get("job_id")
        if job_id is None:
            return
        job = db.get(BuildJob, job_id)
        if (
            job is not None
            and job.project_id == run.project_id
            and job.candidate_sha == (checkpoint.get("submitted") or {}).get("candidate_sha")
            and job.state in {"PENDING", "RUNNING"}
        ):
            job.state, job.updated_at = state, now
            job.result_json = {"error": code}

    def cancel(self, run_id, actor="admin"):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            run = db.get(Run, run_id, populate_existing=True)
            if run is None:
                raise DomainError("NOT_FOUND", 404, "运行不存在")
            if run.state in TERMINAL:
                return run
            run.state, run.phase, run.error_code = "CANCELLED", "CANCELLED", "CANCELLED"
            run.lease_token += 1
            run.lease_expires_at, run.next_retry_at = 0, 0
            run.updated_at = now
            for step in db.scalars(select(RunStep).where(RunStep.run_id == run_id)):
                if step.state != "SUCCEEDED":
                    step.state = "CANCELLED"
                    step.updated_at = now
            for job in db.scalars(
                select(TranslationJob).where(
                    TranslationJob.run_id == run.id,
                    TranslationJob.state == "RUNNING",
                )
            ):
                job.state, job.updated_at = "CANCELLED", now
            self._finish_windows_job(db, run, "CANCELLED", "CANCELLED", now)
            cleanup_run_workspace(db, self.settings, run)
            audit(db, actor, "LOCALIZATION_RUN_CANCELLED", run_id, run.project_id, {})
            return run
