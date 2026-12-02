"""Durable localization runs: extract, translate and write back, resumable per step."""

import io
import json
import shutil
import subprocess
import threading
import time
import zipfile
from contextlib import contextmanager
from copy import copy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_KINDS,
    render_hosted_workflow,
)
from l10n_platform.adapters.sources.git_https import GitHttpsSource
from l10n_platform.adapters.updates import source_rules
from l10n_platform.application import source_workspace
from l10n_platform.application.candidate_commit import (
    CATALOGS,
    CURRENT_WINDOWS_PACKAGER_POLICY,
    WINDOWS_PACKAGER,
    write_candidate,
)
from l10n_platform.application.candidate_delivery import GithubCandidateDelivery
from l10n_platform.application.cleanup import cleanup_run_workspace
from l10n_platform.application.config_service import effective_config, translation_locale
from l10n_platform.application.onboarding import pending_initial_release
from l10n_platform.application.preview_build import PreviewBuild
from l10n_platform.application.scheduled_windows import ScheduledWindows
from l10n_platform.application.translation_service import TranslationService
from l10n_platform.application.upstream_release_source import UpstreamReleaseSource
from l10n_platform.application.windows_build import WindowsBuild, WindowsBuildRepository
from l10n_platform.application.windows_repository import (
    authorize_shared_target,
    shared_build_target,
)
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.failure import UnexpectedBatches, safe_failure
from l10n_platform.policies import LOCALIZATION, RELEASE, T3
from l10n_platform.release import retention, versioning, windows_download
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
    UpstreamPlatformRun,
    UpstreamRelease,
)
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.toolchains import build_arches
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
        locale=None,
        *,
        upstream_release=None,
        platform=None,
        platforms=None,
        shared_localization=False,
    ):
        project = db.get(Project, project_id)
        if project is None:
            raise DomainError("NOT_FOUND", 404, "项目不存在")
        if locale is None:
            locale = translation_locale(project, effective_config(db, project_id)["translation"])
        if project.adapter_id == "t3code" and locale != T3.locale:
            raise DomainError("CAPABILITY_MISSING", 409, "T3 适配器不支持此目标语言")
        if upstream_release is not None and upstream_release.project_id != project_id:
            raise DomainError("SOURCE_CONFLICT", 409, "发行来源不属于此项目")
        binding = None
        shared = (project.build_repository or {}).get("branch")
        if shared and upstream_release is not None:
            target = shared_build_target(self.settings, project.slug)
            authorize_shared_target(project, self.settings, target)
            if not project.enabled or project.build_repository != {
                **asdict(target),
                "installation_verified": True,
            }:
                raise DomainError("CAPABILITY_MISSING", 409, "尚未完成共享建仓，无法开始本地化")
            if upstream_release.repository != repository_name(project.upstream_url):
                raise DomainError("SOURCE_CONFLICT", 409, "发行来源与项目上游不匹配")
        else:
            binding = db.scalar(
                select(RepositoryBinding).where(
                    RepositoryBinding.project_id == project_id,
                    RepositoryBinding.role == "source",
                )
            )
            if binding is None or not binding.verified_refs:
                raise DomainError("CAPABILITY_MISSING", 409, "尚未完成建仓，无法开始本地化")
        initial = pending_initial_release(db, project)
        if initial is not None and (
            upstream_release is None
            or upstream_release.github_release_id != initial.github_release_id
        ):
            raise DomainError("OPERATION_RUNNING", 409, "首轮本地化正在等待探测提交派发")
        if upstream_release is not None:
            head = upstream_release.commit_sha
            source_digest = digest({"head": head, "repository": upstream_release.repository})
        else:
            head = self._locked_head(db, project_id, binding)
            source_digest = binding.source_digest or digest({"head": head})
        if head is None:
            raise DomainError("CAPABILITY_MISSING", 409, "来源锁缺少已核验的默认分支提交")
        pool, _ = selector.pool_revision(db, pool_id)
        if pool.project_id not in (None, project_id):
            raise DomainError("CONFIG_INVALID", 422, "资源池不属于此项目")
        if platform is not None and (upstream_release is None or platform not in project.platforms):
            raise DomainError("CONFIG_INVALID", 422, "调度平台未在项目中启用")
        if (shared_localization or platforms is not None) and (
            upstream_release is None or platform is not None
        ):
            raise DomainError("CONFIG_INVALID", 422, "共享本地化需要发行来源且不能指定单个平台")
        if platforms is not None:
            platforms = list(dict.fromkeys(platforms))
            if not platforms or not set(platforms) <= set(project.platforms):
                raise DomainError("CONFIG_INVALID", 422, "共享运行只能选择已启用的平台")
            shared_localization = True
        else:
            platforms = [platform] if platform is not None else list(project.platforms)
            if upstream_release is not None and platform is None and len(set(platforms)) > 1:
                platforms = list(dict.fromkeys(platforms))
                shared_localization = True

        def _active_platforms(other):
            if other.spec.get("scheduled_platform"):
                return {other.spec["scheduled_platform"]}
            return set(other.spec.get("platforms") or project.platforms)

        active = db.scalars(select(Run).where(Run.project_id == project_id, Run.state.in_(ACTIVE)))
        requested = set(platforms)
        if any(requested & _active_platforms(other) for other in active):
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
        elif shared and upstream_release is not None and execution != "cloud":
            raise DomainError("CONFIG_BLOCKED", 409, "共享构建仓需要云端构建执行策略")
        elif upstream_release is not None and not shared_localization:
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
                **({"shared_localization": True} if shared_localization else {}),
                **({"scheduled_platform": platform} if platform is not None else {}),
                "steps": list(steps),
                "source_head": head,
                "source_digest": source_digest,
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
            {
                "pool_id": pool_id,
                "locale": locale,
                "platforms": platforms if shared_localization else list(project.platforms),
            },
        )
        db.flush()
        return run

    def _shared_platform_steps(self, run, project, *, available_platforms=None):
        if not run.spec.get("shared_localization") or "PUBLISH_CATALOG" in run.spec["steps"]:
            return {}
        if not project.enabled or (
            project.onboarding
            and (not project.onboarding.get("public_builds") or project.page_visibility != "public")
        ):
            return {}
        cloud = run.spec["build_execution"] == "cloud"
        steps = {
            "windows": ("WINDOWS_BUILD", "PUBLISH") if cloud else ("WINDOWS_LOCAL_BUILD",),
            "android": ("ANDROID_BUILD", "PUBLISH")
            if project.page_visibility == "public"
            else ("ANDROID_BUILD",),
        }
        if cloud:
            steps["linux"] = ("LINUX_BUILD", "PUBLISH")
            steps["web"] = ("WEB_BUILD", "PUBLISH")
            if self.settings.web_autodeploy_project_id == project.id:
                steps["web"] += ("WEB_DEPLOY",)
        allowed = set(available_platforms) if available_platforms is not None else None
        return {
            platform: steps[platform]
            for platform in run.spec["platforms"]
            if platform in project.platforms
            and platform in steps
            and (allowed is None or platform in allowed)
        }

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

    def claim(self, maximum=None, now=None):
        maximum = self.settings.runner_concurrency if maximum is None else maximum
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
            # A waiting build holds its own platform lane so a newer run cannot
            # publish ahead of it. Other platforms and shared translation can proceed.
            earlier = aliased(Run)
            platform_predecessor = (
                select(earlier.id)
                .where(
                    earlier.project_id == Run.project_id,
                    earlier.state.in_(ACTIVE),
                    earlier.spec["scheduled_platform"].as_string()
                    == Run.spec["scheduled_platform"].as_string(),
                    (earlier.created_at < Run.created_at)
                    | ((earlier.created_at == Run.created_at) & (earlier.id < Run.id)),
                )
                .correlate(Run)
                .exists()
            )
            for _ in range(maximum):
                run = db.scalar(
                    select(Run)
                    .where(
                        Run.state.in_(ACTIVE),
                        ~platform_predecessor,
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

    def tick(self, maximum=None):
        maximum = self.settings.runner_concurrency if maximum is None else maximum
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

    def _source_paths(self, spec):
        paths = spec.get("generic_paths") or self.settings.extractor_source_path_list()
        if "generic_paths" in spec:
            return paths
        if "upstream_release_id" in spec and not paths:
            paths = ()
        elif not spec.get("shared_localization"):
            return paths
        selected = {
            path
            for platform in spec["platforms"]
            for path in T3.platform_catalogs.get(platform, ())
        }
        shared_paths = (
            path
            for source, target in CATALOGS.items()
            if source in selected
            for path in (source, target)
            if not any(path == scope or path.startswith(scope.rstrip("/") + "/") for scope in paths)
        )
        return tuple(dict.fromkeys((*paths, *shared_paths)))

    def _extract(self, run_id, spec, token):
        head = spec.get("source_head")
        if not isinstance(head, str) or not source_workspace.SHA.fullmatch(head):
            raise DomainError("SOURCE_INVALID", 409, "运行缺少锁定的来源提交")
        with self.sessions() as db:
            project = db.get(Project, self._project_of(db, run_id))
            platforms = list(spec.get("platforms") or project.platforms)
            source_digest = spec.get("source_digest") or digest({"head": head})
        paths = self._source_paths(spec)
        if paths:
            paths = tuple(dict.fromkeys((*paths, *source_rules.SCAN_PATHS)))

        def materialize(mirror, *, scoped=False):
            return source_workspace.materialize(
                mirror,
                head,
                self.settings.workspace_root / project.id / "sources",
                settings=self.settings,
                timeout=self.settings.git_timeout_seconds,
                paths=paths,
                scoped=scoped,
            )

        if "upstream_release_id" in spec:
            if self.release_source is None:
                raise DomainError("CAPABILITY_MISSING", 409, "发行源码拉取器尚未配置")

            def guard():
                with self.sessions() as db:
                    self._fence(db, run_id, token)

            if self.settings.github_incremental_mode and hasattr(
                self.release_source, "incremental_root"
            ):
                root = self.release_source.incremental_root(
                    project.id,
                    spec["upstream_release_id"],
                    head,
                    paths,
                    guard,
                )
            else:
                root = None

            if root is None:
                options = (
                    {"paths": paths}
                    if isinstance(self.release_source, UpstreamReleaseSource)
                    else {}
                )
                with self.release_source.open(
                    project.id, spec["upstream_release_id"], head, guard, **options
                ) as mirror:
                    root = materialize(mirror, scoped=bool(options))
        else:
            root = materialize(
                source_workspace.find_mirror(
                    self.settings.workspace_root, project.id, head, settings=self.settings
                )
            )
        available_platforms = list(platforms)
        skipped_platforms = {}
        if "generic_paths" in spec:
            units = generic_catalog.extract(
                root, spec["generic_paths"], spec.get("locale", LOCALIZATION.default_locale)
            )
        elif spec.get("shared_localization") and len(platforms) > 1:
            try:
                units = self.extractor.extract(
                    root,
                    source_digest,
                    platforms,
                    adapter_revision=self.settings.extractor_revision,
                )
            except DomainError as error:
                if error.code not in {"SOURCE_CATALOG_UNAVAILABLE", "SOURCE_INVALID"}:
                    raise
                units, available_platforms = [], []
                last_error = error
                for item in platforms:
                    try:
                        units.extend(
                            self.extractor.extract(
                                root,
                                source_digest,
                                [item],
                                adapter_revision=self.settings.extractor_revision,
                            )
                        )
                        available_platforms.append(item)
                    except DomainError as item_error:
                        if item_error.code not in {"SOURCE_CATALOG_UNAVAILABLE", "SOURCE_INVALID"}:
                            raise
                        skipped_platforms[item] = item_error.code
                        last_error = item_error
                if not available_platforms:
                    raise last_error from None
        else:
            units = self.extractor.extract(
                root,
                source_digest,
                platforms,
                adapter_revision=self.settings.extractor_revision,
            )
        prepared = self.translation_service.prepare(
            project.id,
            units,
            self.settings.extractor_revision,
            source_lock_id=head,
            guard=self._guard(run_id, token),
        )
        detected = source_rules.scan(root)
        desktop = sorted({"windows", "linux"}.intersection(available_platforms))
        update_policy = {"disable_expo_ota": "android" in available_platforms}
        base = (self.settings.public_base_url or "").rstrip("/")
        if detected and desktop and base and project.page_visibility == "public":
            suffix = desktop[0] if len(desktop) == 1 else "${os}"
            update_policy["electron_update_url"] = (
                f"{base}/api/public/v1/projects/{project.slug}/updates/{suffix}"
            )
        return {
            "detected_update_sources": detected,
            "update_source_policy": update_policy,
            "snapshot_id": prepared["snapshot_id"],
            "digest": prepared["digest"],
            "units": len(prepared["unit_ids"]),
            "source_head": head,
            "source_digest": source_digest,
            "available_platforms": available_platforms,
            **({"skipped_platforms": skipped_platforms} if skipped_platforms else {}),
        }

    def _translate(self, run_id, spec, token):
        # TranslationService plans by unique unit ID across all snapshot occurrences.
        snapshot_id = self._step_result(run_id, "EXTRACT")["snapshot_id"]
        project_id = self._project(run_id)
        result = self.translation_service.translate(
            project_id,
            spec["pool_id"],
            locale=spec.get("locale", LOCALIZATION.default_locale),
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
                        # Freeze the accepted snapshot across all language files for one commit.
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
                    locale=spec.get("locale", LOCALIZATION.default_locale),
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
            shared_binding = (db.get(Project, project_id).build_repository or {}).get("branch")
        frozen = spec.get("frozen_catalogs")
        if not frozen or digest(frozen) != self._step_result(run_id, "WRITE")["digest"]:
            raise DomainError("SOURCE_CONFLICT", 409, "发行译文快照摘要不一致")

        def guard():
            with self.sessions() as db:
                self._fence(db, run_id, token)

        head = spec["source_head"]
        rendered = {} if "PUBLISH_CATALOG" in spec["steps"] else None
        detected = spec.get("detected_update_sources", ()) if rendered is None else ()
        policy = spec.get("update_source_policy", {})
        update_options = (
            {
                "detected_update_sources": detected,
                "electron_update_url": policy.get("electron_update_url"),
                "disable_expo_ota": policy.get("disable_expo_ota", False),
            }
            if detected
            else {}
        )
        update_paths = source_rules.rewrite_paths(detected)
        if (
            isinstance(self.release_source, UpstreamReleaseSource)
            and isinstance(self.candidate_delivery, GithubCandidateDelivery)
            and (
                shared_binding
                or (
                    spec.get("build_execution") == "cloud"
                    and rendered is None
                    and any(
                        isinstance(
                            self.scheduled_windows
                            if platform == "windows"
                            else self.hosted_builds.get(platform),
                            ScheduledWindows,
                        )
                        for platform in spec["platforms"]
                    )
                )
            )
        ):
            generic = "generic_paths" in spec
            targets = (
                {
                    path: generic_catalog.target_path(
                        path, spec.get("locale", LOCALIZATION.default_locale)
                    )
                    for path in frozen
                }
                if generic
                else CATALOGS
            )
            paths = [*frozen, *(targets[path] for path in frozen if targets.get(path))]
            paths.extend(update_paths)
            windows_policy = (
                CURRENT_WINDOWS_PACKAGER_POLICY if "windows" in spec["platforms"] else None
            )
            if windows_policy:
                paths.append(WINDOWS_PACKAGER)
            patch_files = {}
            with self.release_source.open(
                project_id, spec["upstream_release_id"], head, guard, paths=paths
            ) as repo:
                candidate = write_candidate(
                    repo,
                    head,
                    frozen,
                    timestamp,
                    guard=guard,
                    generic=generic,
                    locale=spec.get("locale", LOCALIZATION.default_locale),
                    rendered=patch_files,
                    strip_workflows=True,
                    orphan=True,
                    windows_packager_policy=windows_policy,
                    **update_options,
                    settings=self.settings,
                )
            if rendered is not None:
                with self.sessions() as db:
                    destination = self.candidate_delivery._patch_destination(db, project_id)
                return {
                    "candidate_sha": candidate,
                    "source_head": head,
                    "github_repo_id": destination[3],
                    "_delivery_destination": destination,
                    "_rendered_catalogs": patch_files,
                }
            return self.candidate_delivery.freeze_patch(
                project_id, head, candidate, timestamp, patch_files, guard
            )

        # Incremental roots contain catalogs only. A build candidate needs the full tree.
        shared_build = spec.get("shared_localization") and rendered is None
        extracted_platforms = (
            self._step_result(run_id, "EXTRACT").get("available_platforms") or spec["platforms"]
            if shared_build
            else spec["platforms"]
        )
        delivery_service = self.candidate_delivery
        if (
            shared_build
            and self.settings.github_incremental_mode
            and isinstance(delivery_service, GithubCandidateDelivery)
        ):
            delivery_service = copy(delivery_service)
            delivery_service.settings = self.settings.model_copy(
                update={"github_incremental_mode": False}
            )
        if (
            not shared_build
            and self.settings.github_incremental_mode
            and hasattr(self.release_source, "incremental_root")
        ):
            with TemporaryDirectory(
                prefix="incremental-commit-", dir=self.settings.workspace_root
            ) as temporary:
                root = self.release_source.incremental_root(
                    project_id,
                    spec["upstream_release_id"],
                    head,
                    (*self._source_paths(spec), *update_paths),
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
                    locale=spec.get("locale", LOCALIZATION.default_locale),
                    rendered=rendered,
                    strip_workflows="build_execution" in spec
                    or "WINDOWS_BUILD" in spec.get("steps", ()),
                    **update_options,
                    settings=self.settings,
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
                    locale=spec.get("locale", LOCALIZATION.default_locale),
                    rendered=rendered,
                    strip_workflows="build_execution" in spec
                    or "WINDOWS_BUILD" in spec.get("steps", ()),
                    windows_packager_policy=(
                        CURRENT_WINDOWS_PACKAGER_POLICY
                        if bool(shared_build)
                        and spec["build_execution"] == "cloud"
                        and "windows" in extracted_platforms
                        else None
                    ),
                    **update_options,
                    settings=self.settings,
                )
                delivery = (
                    delivery_service.push(project_id, run_id, repo, candidate, guard)
                    if delivery_service is not None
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
                        "name": (
                            "locales-"
                            + run.spec.get("locale", LOCALIZATION.default_locale)
                            + ".zip"
                        ),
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
                download_lease_seconds=self.settings.download_lease_seconds,
            )
            return {**saved, "state": "PUBLISHED"}

    def _build_inputs(self, run_id):
        with self.sessions() as db:
            spec = db.get(Run, run_id).spec
        if spec.get("shared_run_id"):
            return spec["shared_candidate"], spec["write_summary"]["digest"]
        return self._step_result(run_id, "COMMIT"), self._step_result(run_id, "WRITE")["digest"]

    @contextmanager
    def _open_shared_candidate(self, project_id, parent_id, destination, commit, guard):
        delivery = self.candidate_delivery
        if not isinstance(delivery, GithubCandidateDelivery) or not destination:
            raise DomainError("CAPABILITY_MISSING", 409, "共享候选仓库尚未配置")
        if (
            commit.get("github_repo_id") != destination[3]
            or commit.get("candidate_ref") != f"refs/heads/l10nflow/candidate/{parent_id}"
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "共享候选交付回执不一致")
        with self.sessions() as db:
            delivery.authorize_receipt(db, project_id, destination)
            snapshot = delivery.github.network_snapshot(db, project_id)
        client = delivery.github.client(snapshot)
        _, owner, name, repo_id, target, _, installation_id = destination
        access = client.verify_repository(
            owner,
            name,
            repo_id,
            installation_id,
            client.installation_token(self.settings),
            permissions={"contents": "read"},
        )
        source = delivery.source_factory(
            self.settings.workspace_root,
            client.network,
            settings=self.settings,
            guard=guard,
        )
        with TemporaryDirectory(
            prefix="shared-candidate-", dir=self.settings.workspace_root
        ) as tmp:
            repo = Path(tmp)
            source.run(["init", "--bare"], cwd=repo)
            source.run(
                [
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--",
                    target,
                    commit["candidate_ref"],
                ],
                cwd=repo,
                token=access,
                target=target,
            )
            sha = source.run(["rev-parse", "--verify", "FETCH_HEAD^{commit}"], cwd=repo).strip()
            if sha != commit["candidate_sha"]:
                raise DomainError("SOURCE_CONFLICT", 409, "共享候选引用已变化")
            source.run(["update-ref", "refs/heads/candidate", sha], cwd=repo)
            source.run(["symbolic-ref", "HEAD", "refs/heads/candidate"], cwd=repo)
            yield repo

    def _preview(self, platform, run_id, token):
        service = self.preview_build
        if service is None:
            raise DomainError("CONFIG_BLOCKED", 409, "构建执行器未配置")
        with self.sessions() as db:
            run = self._fence(db, run_id, token)
            spec, project_id = run.spec, run.project_id
        if spec.get("shared_run_id") and isinstance(service, PreviewBuild):
            if spec["build_execution"] != "local":
                raise DomainError("CAPABILITY_MISSING", 409, "共享 Android 候选需要 Actions 构建仓")
            service = copy(service)
            runner = service.runner
            destination = tuple(spec.get("candidate_destination") or ())

            def guard():
                with self.sessions() as db:
                    self._fence(db, run_id, token)
                    self.candidate_delivery.authorize_receipt(db, project_id, destination)

            def run_local(args, **kwargs):
                with self._open_shared_candidate(
                    project_id, spec["shared_run_id"], destination, spec["shared_candidate"], guard
                ) as repo:
                    request = Path(args[1])
                    payload = json.loads(request.read_text(encoding="utf-8"))
                    payload["upstream"] = repo.as_uri()
                    request.write_text(json.dumps(payload), encoding="utf-8")
                    return runner(args, **kwargs)

            service.runner = run_local
        frozen_digest = (
            spec["write_summary"]["digest"]
            if spec.get("shared_run_id")
            else self._step_result(run_id, "WRITE")["digest"]
        )
        result = service.tick(
            platform,
            run_id,
            fence=lambda db: self._fence(db, run_id, token),
            frozen_digest=frozen_digest,
        )
        if result["state"] == "WAITING":
            raise RunDeferred(
                "WAITING_RESOURCE", "KAGGLE_BUILD_PENDING", self.settings.preview_build_poll_seconds
            )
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
        commit, frozen_digest = self._build_inputs(run_id)
        with self.sessions() as db:
            shared = self._fence(db, run_id, token).spec.get("shared_run_id")
        if shared and "patch_lock" not in commit and isinstance(service, ScheduledWindows):
            self._stage_shared_actions(service, run_id, token, platform, commit)
        result = service.tick(
            run_id,
            fence=lambda db: self._fence(db, run_id, token),
            commit=commit,
            frozen_digest=frozen_digest,
        )
        if result["state"] == "WAITING":
            raise RunDeferred(
                "WAITING_RESOURCE",
                f"{platform.upper()}_BUILD_PENDING",
                self.settings.hosted_build_poll_seconds,
            )
        if result["state"] != "VERIFIED":
            raise DomainError("BUILD_INVALID", 409, f"{platform} 构建未成功")
        return result

    def _stage_shared_actions(self, service, run_id, token, platform, commit):
        # Prepare the standard submission checkpoint so ScheduledWindows can reuse its
        # existing dispatch, recovery and collection flow without writing translations.
        key = service.checkpoint_key
        with self.sessions() as db:
            run = self._fence(db, run_id, token)
            project_id = run.project_id
            parent_id = run.spec["shared_run_id"]
            destination = tuple(run.spec.get("candidate_destination") or ())
        if not destination:
            raise DomainError("CAPABILITY_MISSING", 409, "共享候选缺少 Git 交付回执")

        def authorize(db):
            current = self._fence(db, run_id, token)
            project = db.get(Project, project_id)
            if platform not in project.platforms or (
                project.onboarding
                and (
                    not project.onboarding.get("public_builds")
                    or project.page_visibility != "public"
                )
            ):
                raise DomainError("CONFIG_BLOCKED", 409, "项目未授权目标平台构建")
            service.delivery.authorize_receipt(db, project_id, destination)
            return current

        with self.sessions() as db:
            checkpoint = authorize(db).spec.get(key)
            if checkpoint and "submitted" in checkpoint:
                if checkpoint["submitted"]["candidate_sha"] != commit["candidate_sha"]:
                    raise DomainError("SOURCE_CONFLICT", 409, "构建任务的共享候选已变化")
                return
        selected = service.override or (
            WindowsBuildRepository(**checkpoint["target"])
            if checkpoint
            else service.provisioner.resolve(project_id, destination, fence=authorize)
        )

        with write_transaction(self.sessions) as db:
            run = authorize(db)
            project = db.get(Project, project_id)
            upstream = repository_name(project.upstream_url)
            if upstream is None or f"{selected.owner}/{selected.name}".casefold() == upstream:
                raise DomainError("CONFIG_INVALID", 409, "独立构建仓不可使用上游仓库")
            checkpoint = run.spec.get(key)
            if checkpoint is None:
                release = versioning.reserve_hosted_build(db, run, platform)
                checkpoint = {
                    "target": asdict(selected),
                    "version": release.version,
                    "expires_at": int(time.time()) + self.settings.hosted_build_deadline_seconds,
                }
                run.spec = {**run.spec, key: checkpoint}
            snapshot = service.github.network_snapshot(db, project_id)

        def check_target(db):
            current = authorize(db)
            # Older checkpoints did not serialize the newer optional target fields.
            locked_target = {
                "public": False,
                "branch": None,
                "multi_platform": False,
                **checkpoint["target"],
            }
            if current.spec.get(key) != checkpoint or locked_target != asdict(selected):
                raise DomainError("SOURCE_CONFLICT", 409, "本轮构建任务锁已变化")
            if service.override is None:
                project = db.get(Project, project_id)
                legacy = not selected.branch and not selected.multi_platform
                saved = project.build_binding(platform, legacy=legacy) or {}
                saved_target = {"public": False, "branch": None, "multi_platform": False, **saved}
                if (
                    not saved.get("installation_verified")
                    or saved.get("owner") != destination[1]
                    or saved.get("installation_id") != destination[6]
                    or any(
                        saved_target.get(name) != value for name, value in asdict(selected).items()
                    )
                ):
                    raise DomainError("SOURCE_CONFLICT", 409, "本轮构建仓配置已变更")
            service._check_deadline(checkpoint)
            return current

        def guard():
            with self.sessions() as db:
                check_target(db)

        builder = WindowsBuild(
            service.github.client(snapshot),
            self.settings,
            selected,
            service.collection,
            platform=platform,
        )
        if self.settings.windows_public_acceptance_repo_id is not None:
            builder.public_scope = (project_id, run_id)
        repo, access, preflight = builder._authorize(
            {commit["github_repo_id"]}, guard, submitting=True, dispatch=True
        )
        with self._open_shared_candidate(
            project_id, parent_id, destination, commit, guard
        ) as source:
            transport = GitHttpsSource(
                self.settings.workspace_root,
                builder.client.network,
                settings=self.settings,
                guard=guard,
            )
            ref = transport.push_candidate(
                source, f"https://github.com/{repo}.git", access, run_id, commit["candidate_sha"]
            )
        with write_transaction(self.sessions) as db:
            run = check_target(db)
            job = service.builds.create(
                db,
                project_id,
                checkpoint["version"],
                platform,
                build_arches(self.settings.toolchains)[platform],
                commit["candidate_sha"],
                digest({"workflow": render_hosted_workflow(platform, self.settings.toolchains)}),
                BUILD_KINDS[platform],
            )
            job.state = "RUNNING"
            run.spec = {
                **run.spec,
                key: {
                    **checkpoint,
                    "job_id": job.id,
                    "submitted": {
                        "repository_id": selected.repository_id,
                        "candidate_sha": commit["candidate_sha"],
                        "candidate_ref": ref,
                        "installer_version": checkpoint["version"],
                        "workflow_id": preflight.get("workflow_id"),
                        "trigger": "dispatch",
                    },
                },
            }

    def _publish_windows(self, run_id, token, *, platform="windows"):
        built = self._step_result(run_id, f"{platform.upper()}_BUILD")
        if self.candidate_delivery is None:
            raise DomainError("CAPABILITY_MISSING", 409, "Windows 发布授权尚未配置")
        if platform in {"web", "linux"} and self.platform_releases is None:
            raise DomainError("CAPABILITY_MISSING", 409, f"{platform} 渠道发布服务尚未配置")
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            self.candidate_delivery.authorize_receipt(
                db, run.project_id, tuple(run.spec.get("candidate_destination") or ())
            )
            release, artifact = windows_download.stage(
                db, run, built, platform=platform, toolchains=self.settings.toolchains
            )
            self._verify_shared_artifact(run, artifact)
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
                download_lease_seconds=self.settings.download_lease_seconds,
            )
            result = {"state": "PUBLISHED", "version": release.version, "artifact_id": artifact.id}
            if platform in {"web", "linux"}:
                publish_key = f"{platform}_publish"
                saved = dict(run.spec.get(publish_key) or {})
                if (
                    saved.get("version") == release.version
                    and saved.get("artifact_id") == artifact.id
                    and isinstance(saved.get("manifest"), dict)
                ):
                    manifest = saved["manifest"]
                else:
                    outcome = self.platform_releases.publish_website_channel(
                        db,
                        run.project_id,
                        release.version,
                        platform,
                        artifact.id,
                    )
                    manifest = outcome["manifest"]
                    run.spec = {
                        **run.spec,
                        publish_key: {
                            "version": release.version,
                            "artifact_id": artifact.id,
                            "manifest": manifest,
                            "state": "PUBLISHED",
                        },
                    }
                result["manifest"] = manifest
            return result

    @staticmethod
    def _verify_shared_artifact(run, artifact):
        candidate = run.spec.get("shared_candidate")
        if candidate and artifact.candidate_sha != candidate["candidate_sha"]:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品与锁定的共享候选不一致")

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
            if run.spec.get("shared_run_id"):
                if self.candidate_delivery is None:
                    raise DomainError("CAPABILITY_MISSING", 409, "Android 发布授权尚未配置")
                self.candidate_delivery.authorize_receipt(
                    db, project.id, tuple(run.spec.get("candidate_destination") or ())
                )
            checkpoint = dict(run.spec.get("android_publish") or {})
            if checkpoint:
                release = versioning.require(db, project.id, checkpoint["version"], "android")
                artifact = db.get(Artifact, checkpoint["artifact_id"])
                if artifact is None or artifact.release_id != release.id:
                    raise DomainError("ARTIFACT_MISMATCH", 409, "Android 发布检查点不一致")
                if release.state == "RESERVED":
                    release.source_sha = versioning.upstream_sha(run)
            else:
                artifact = db.get(Artifact, built_artifact_id)
                if (
                    artifact is None
                    or artifact.project_id != project.id
                    or artifact.kind != "installer"
                ):
                    raise DomainError("ARTIFACT_MISMATCH", 409, "Android 构建制品回执不一致")
                if artifact.release_id is None:
                    if artifact.candidate_sha != run.spec["source_head"]:
                        raise DomainError("ARTIFACT_MISMATCH", 409, "Android 构建制品回执不一致")
                    release = versioning.reserve(db, project.id, "android")
                    artifact.release_id = release.id
                else:
                    release = db.get(Release, artifact.release_id)
                    if (
                        release is None
                        or release.project_id != project.id
                        or release.platform != "android"
                    ):
                        raise DomainError("ARTIFACT_MISMATCH", 409, "Android 构建发行不一致")
                release.source_sha = versioning.upstream_sha(run)
                release.release_lock = {
                    "delivery_intent": "android_website",
                    "hosted_download": {
                        "artifact_id": artifact.id,
                        "sha256": artifact.sha256,
                        "kind": artifact.kind,
                        "candidate_sha": artifact.candidate_sha,
                        "name": RELEASE.platforms["android"].cloud_asset,
                    },
                    "artifact_ids": [artifact.id],
                }
                checkpoint = {"version": release.version, "artifact_id": artifact.id}
                run.spec = {**run.spec, "android_publish": checkpoint}
            self._verify_shared_artifact(run, artifact)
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
                from l10n_platform.policies import resolve_channel_arch

                android_arch = resolve_channel_arch(self.settings, "android")
                head = db.get(
                    ChannelHead,
                    (project.id, "android", android_arch, "stable"),
                )
                saved_manifest = (run.spec.get("android_publish") or {}).get("manifest")
                if saved_manifest:
                    manifest = saved_manifest
                    # A historical retry must never replace a newer release on the channel.
                    if head is not None and any(
                        entry.get("id") == artifact.id
                        for entry in head.manifest_json["signed"]["artifacts"]
                    ):
                        manifest = self.platform_releases.releases.refresh_android_channel(db, head)
                else:
                    outcome = self.platform_releases.publish_in_transaction(
                        db,
                        project.id,
                        release.version,
                        "android",
                        android_arch,
                        "stable",
                        artifact.id,
                        {},
                        head.sequence if head else 0,
                    )
                    manifest = outcome["manifest"]
                if manifest != saved_manifest:
                    run.spec = {
                        **run.spec,
                        "android_publish": {
                            **(run.spec.get("android_publish") or {}),
                            "manifest": manifest,
                            "state": "PUBLISHED",
                        },
                    }
                retention.enforce(
                    db,
                    project.id,
                    retention.effective_count(
                        db, project.id, self.settings.release_retention_count
                    ),
                    protect={release.id},
                    download_lease_seconds=self.settings.download_lease_seconds,
                )
                return_result = {
                    "state": "PUBLISHED",
                    "version": release.version,
                    "artifact_id": artifact.id,
                    "manifest": manifest,
                }
            else:
                raise DomainError("PRECONDITION_FAILED", 409, "Android 发行状态无效")
        if manual:
            raise RunDeferred(
                "WAITING_RESOURCE",
                "ANDROID_APPROVAL_PENDING",
                self.settings.release_approval_poll_seconds,
            )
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
                raise RunDeferred(
                    "WAITING_RESOURCE",
                    "WEB_APPROVAL_PENDING",
                    self.settings.release_approval_poll_seconds,
                )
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
            thread.join(timeout=self.settings.run_heartbeat_join_timeout_seconds)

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
            if step.name == "EXTRACT":
                run.spec = {
                    **run.spec,
                    "detected_update_sources": result["detected_update_sources"],
                    "update_source_policy": result["update_source_policy"],
                }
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
                patch = result.pop("_translation_patch", None)
                if patch is not None:
                    run.spec = {**run.spec, "translation_patch": patch}
                rendered = result.pop("_rendered_catalogs", None)
                if rendered is not None:
                    run.spec = {**run.spec, "rendered_catalogs": rendered}
                if run.spec.get("shared_localization") or {
                    "WINDOWS_BUILD",
                    "WEB_BUILD",
                    "LINUX_BUILD",
                    "ANDROID_BUILD",
                    "PUBLISH_CATALOG",
                }.intersection(run.spec.get("steps", ())):
                    run.spec = {**run.spec, "candidate_destination": destination}
            if step.name == "COMMIT" and run.spec.get("shared_localization"):
                self._dispatch_shared_platforms(db, run, result, now)
            step.state, step.result = "SUCCEEDED", result
            step.finished_at, step.updated_at = now, now

    def _dispatch_shared_platforms(self, db, run, commit, now):
        project = db.get(Project, run.project_id)
        extract = db.scalar(
            select(RunStep).where(
                RunStep.run_id == run.id, RunStep.name == "EXTRACT", RunStep.state == "SUCCEEDED"
            )
        )
        available = (extract.result or {}).get("available_platforms") if extract else None
        platform_steps = self._shared_platform_steps(run, project, available_platforms=available)
        if not platform_steps:
            return
        release_id = run.spec["upstream_release_id"]
        release = db.get(UpstreamRelease, (project.id, release_id))
        if release is None or release.commit_sha != run.spec["source_head"]:
            raise DomainError("SOURCE_CONFLICT", 409, "共享运行的发行来源锁已变化")
        write = db.scalar(
            select(RunStep).where(
                RunStep.run_id == run.id, RunStep.name == "WRITE", RunStep.state == "SUCCEEDED"
            )
        )
        summary = write.result if write else None
        catalogs = run.spec.get("frozen_catalogs") or {}
        candidate = commit.get("candidate_sha")
        if (
            not isinstance(candidate, str)
            or not source_workspace.SHA.fullmatch(candidate)
            or not summary
            or not catalogs
            or summary.get("digest") != digest(catalogs)
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "共享候选与写回摘要不一致")

        links = db.scalars(
            select(UpstreamPlatformRun)
            .join(
                UpstreamRelease,
                (UpstreamRelease.project_id == UpstreamPlatformRun.project_id)
                & (UpstreamRelease.github_release_id == UpstreamPlatformRun.github_release_id),
            )
            .where(
                UpstreamRelease.project_id == project.id,
                UpstreamRelease.repository == release.repository,
                UpstreamRelease.tag == release.tag,
                UpstreamRelease.commit_sha == release.commit_sha,
                UpstreamPlatformRun.platform.in_(platform_steps),
            )
        ).all()
        for platform, steps in platform_steps.items():
            existing = [link for link in links if link.platform == platform]
            if any(link.run_id != run.id for link in existing):
                continue
            preview = steps[0] == "WINDOWS_LOCAL_BUILD" or (
                platform == "android" and run.spec["build_execution"] == "local"
            )
            child = Run(
                project_id=project.id,
                kind="LOCALIZE",
                state="PENDING",
                phase="QUEUED",
                spec={
                    "shared_run_id": run.id,
                    "upstream_release_id": release_id,
                    "source_head": candidate if preview else run.spec["source_head"],
                    "source_digest": run.spec["source_digest"],
                    "build_execution": run.spec["build_execution"],
                    "locale": run.spec["locale"],
                    "platforms": [platform],
                    "scheduled_platform": platform,
                    "steps": list(steps),
                    "shared_candidate": commit,
                    "candidate_destination": run.spec.get("candidate_destination"),
                    "write_summary": summary,
                    **({"frozen_catalogs": catalogs} if preview else {}),
                },
                created_by=run.created_by,
                created_at=now,
                updated_at=now,
            )
            db.add(child)
            db.flush()
            db.add_all(
                RunStep(
                    run_id=child.id,
                    project_id=project.id,
                    name=name,
                    position=position,
                    state="PENDING",
                    created_at=now,
                    updated_at=now,
                )
                for position, name in enumerate(steps, start=1)
            )
            for link in existing:
                link.run_id = child.id
            if not any(link.github_release_id == release_id for link in existing):
                db.add(
                    UpstreamPlatformRun(
                        project_id=project.id,
                        github_release_id=release_id,
                        platform=platform,
                        run_id=child.id,
                    )
                )
            audit(
                db,
                "runner",
                "LOCALIZATION_RUN_QUEUED",
                child.id,
                project.id,
                {"shared_run_id": run.id, "platforms": [platform]},
            )
        if release.localization_run_id is None:
            release.localization_run_id = run.id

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
            run.next_retry_at = now + max(
                self.settings.run_defer_min_seconds,
                int(deferred.retry_after or self.settings.run_defer_default_seconds),
            )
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
                state, delay = "CONFIG_BLOCKED", self.settings.run_config_blocked_retry_seconds
            elif code in TERMINAL_CODES:
                state, delay = "FAILED", 0
            elif retryable:
                state, delay = (
                    "WAITING_NETWORK",
                    max(self.settings.run_network_retry_min_seconds, int(retry_after or 0)),
                )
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
        key = f"{platform}_build" if platform in {"web", "linux", "android"} else "windows_build"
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

    def retry(self, db, actor, run_id):
        """Retry a failed run, reusing shared localization and upstream platform bindings."""
        run = db.get(Run, run_id, populate_existing=True)
        if run is None:
            raise DomainError("NOT_FOUND", 404, "运行不存在")
        if run.state != "FAILED":
            raise DomainError("PRECONDITION_FAILED", 409, "仅失败的运行支持重试")
        project = db.get(Project, run.project_id)
        if project is None:
            raise DomainError("NOT_FOUND", 404, "项目不存在")
        spec = dict(run.spec or {})
        scheduled_platform = spec.get("scheduled_platform")
        upstream_release_id = spec.get("upstream_release_id")
        if spec.get("shared_run_id") and scheduled_platform and upstream_release_id is not None:
            active = db.scalars(
                select(Run).where(Run.project_id == run.project_id, Run.state.in_(ACTIVE))
            )
            for other in active:
                other_platforms = (
                    {other.spec["scheduled_platform"]}
                    if other.spec.get("scheduled_platform")
                    else set(other.spec.get("platforms") or project.platforms)
                )
                if scheduled_platform in other_platforms:
                    raise DomainError("OPERATION_RUNNING", 409, "已有重叠的本地化运行正在进行")
            now = int(time.time())
            child_spec = {
                key: spec[key]
                for key in (
                    "shared_run_id",
                    "upstream_release_id",
                    "source_head",
                    "source_digest",
                    "build_execution",
                    "locale",
                    "platforms",
                    "scheduled_platform",
                    "steps",
                    "shared_candidate",
                    "candidate_destination",
                    "write_summary",
                    "frozen_catalogs",
                    "translation_patch",
                )
                if key in spec
            }
            steps = tuple(child_spec.get("steps") or ())
            if not steps:
                raise DomainError("CONFIG_INVALID", 409, "失败运行缺少可重试步骤")
            retried = Run(
                project_id=run.project_id,
                kind=run.kind,
                state="PENDING",
                phase="QUEUED",
                spec=child_spec,
                created_by=run.created_by,
                created_at=now,
                updated_at=now,
            )
            db.add(retried)
            db.flush()
            for position, name in enumerate(steps, 1):
                db.add(
                    RunStep(
                        run_id=retried.id,
                        project_id=run.project_id,
                        name=name,
                        position=position,
                        state="PENDING",
                        created_at=now,
                        updated_at=now,
                    )
                )
            link = db.get(
                UpstreamPlatformRun,
                (run.project_id, upstream_release_id, scheduled_platform),
            )
            if link is not None:
                if link.run_id != run.id:
                    raise DomainError("CONFLICT", 409, "该运行已有更新的重试记录")
                link.run_id = retried.id
            else:
                db.add(
                    UpstreamPlatformRun(
                        project_id=run.project_id,
                        github_release_id=upstream_release_id,
                        platform=scheduled_platform,
                        run_id=retried.id,
                    )
                )
            audit(
                db,
                actor.id if hasattr(actor, "id") else str(actor),
                "LOCALIZATION_RUN_RETRIED",
                retried.id,
                run.project_id,
                {"retried_from": run.id, "platform": scheduled_platform},
            )
            db.flush()
            return retried
        upstream = (
            db.get(UpstreamRelease, (run.project_id, upstream_release_id))
            if upstream_release_id is not None
            else None
        )
        pool_id = spec.get("pool_id") or (
            (effective_config(db, run.project_id)["schedule"]["content"] or {}).get(
                "localization_pool_id"
            )
        )
        retried = self.enqueue(
            db,
            actor,
            run.project_id,
            pool_id,
            spec.get("locale"),
            upstream_release=upstream,
            platform=scheduled_platform,
        )
        if upstream_release_id is not None:
            for link in db.scalars(
                select(UpstreamPlatformRun).where(
                    UpstreamPlatformRun.project_id == run.project_id,
                    UpstreamPlatformRun.github_release_id == upstream_release_id,
                    UpstreamPlatformRun.run_id == run.id,
                )
            ):
                link.run_id = retried.id
        return retried
