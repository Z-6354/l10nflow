"""Persist Windows submission and collection checkpoints inside the localization run."""

import base64
import binascii
import hashlib
import time
from dataclasses import asdict

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_KINDS,
    output_name,
    render_hosted_workflow,
)
from l10n_platform.application.candidate_commit import (
    CURRENT_WINDOWS_PACKAGER_POLICY,
    upgrade_windows_patch,
)
from l10n_platform.application.windows_build import (
    WindowsBuild,
    WindowsBuildRepository,
    build_update_inputs,
)
from l10n_platform.application.windows_repository import (
    WindowsRepositoryProvisioner,
    authorize_shared_target,
)
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.storage.models import Artifact, BuildJob, Project, Run
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.toolchains import build_arches

MAX_COLLECTION_WINDOW_SECONDS = 24 * 60 * 60


class ScheduledWindows:
    def __init__(
        self,
        sessions,
        settings,
        github,
        delivery,
        release_source,
        builds,
        collection,
        *,
        platform="windows",
    ):
        self.sessions, self.settings, self.github = sessions, settings, github
        self.delivery, self.release_source, self.builds = delivery, release_source, builds
        self.collection = collection
        self.platform = platform
        self.checkpoint_key = f"{platform}_build"
        self.override = None
        if platform == "windows" and settings.windows_build_repository:
            owner, name = settings.windows_build_repository.split("/", 1)
            self.override = WindowsBuildRepository(
                owner,
                name,
                settings.windows_build_repository_id,
                settings.windows_build_installation_id,
            )
        self.provisioner = WindowsRepositoryProvisioner(
            sessions, github, delivery, platform=platform
        )

    def tick(self, run_id, *, fence, commit, frozen_digest):
        def authorize_run(db):
            current = fence(db)
            project = db.get(Project, current.project_id)
            if project.onboarding and (
                not project.onboarding.get("public_builds") or project.page_visibility != "public"
            ):
                raise DomainError("CONFIG_BLOCKED", 409, "项目未授权公开构建")
            return current

        def authorize_target(project, selected, destination):
            if selected.branch:
                authorize_shared_target(project, self.settings, selected)
                if destination[0] != f"cloud:{project.id}":
                    raise DomainError("SOURCE_CONFLICT", 409, "共享构建仓必须使用已锁定的补丁交付")
            elif selected == self.override and not selected.multi_platform:
                return
            legacy = not selected.branch and not selected.multi_platform
            saved = project.build_binding(self.platform, legacy=legacy) or {}
            saved_target = {"public": False, "branch": None, "multi_platform": False, **saved}
            if not saved.get("installation_verified") or any(
                saved_target.get(key) != value for key, value in asdict(selected).items()
            ):
                raise DomainError("SOURCE_CONFLICT", 409, "本轮构建仓配置已变更")
            if (
                not selected.branch
                and not destination[0].startswith("cloud:")
                and (
                    saved.get("installation_id") != destination[6]
                    or saved.get("owner") != destination[1]
                )
            ):
                raise DomainError("SOURCE_CONFLICT", 409, "本轮构建仓安装已变更")

        with write_transaction(self.sessions) as db:
            run = authorize_run(db)
            spec, project_id, timestamp = run.spec, run.project_id, run.created_at
            destination = spec.get("candidate_destination")
            if (
                not destination
                or len(destination) < 4
                or destination[3] != commit.get("github_repo_id")
            ):
                raise DomainError("SOURCE_CONFLICT", 409, "缺少本轮 Git 交付授权回执")
            destination = tuple(destination)
            self.delivery.authorize_receipt(db, project_id, destination)
            shared = destination[0] == f"cloud:{project_id}"
            selected = None if shared else self.override
            checkpoint = spec.get(self.checkpoint_key)
            if checkpoint is not None:
                locked = WindowsBuildRepository(**checkpoint["target"])
                if selected is not None and locked != selected:
                    raise DomainError("SOURCE_CONFLICT", 409, "本轮 Windows 构建仓配置已变更")
                authorize_target(db.get(Project, project_id), locked, destination)
                selected = locked
        if selected is None:
            selected = self.provisioner.resolve(project_id, destination, fence=authorize_run)
        target = asdict(selected)
        with write_transaction(self.sessions) as db:
            run = authorize_run(db)
            self.delivery.authorize_receipt(db, project_id, destination)
            spec = run.spec
            project = db.get(Project, project_id)
            authorize_target(project, selected, destination)
            upstream = repository_name(project.upstream_url)
            if upstream is None or f"{selected.owner}/{selected.name}".casefold() == upstream:
                raise DomainError("CONFIG_INVALID", 409, "Windows 构建仓不可使用上游仓库")
            checkpoint = spec.get(self.checkpoint_key)
            if checkpoint is None:
                release = versioning.reserve_hosted_build(db, run, self.platform)
                checkpoint = {
                    "target": target,
                    "version": release.version,
                    "candidate_policy": CURRENT_WINDOWS_PACKAGER_POLICY
                    if self.platform == "windows"
                    else None,
                }
                run.spec = {**spec, self.checkpoint_key: checkpoint}
            if WindowsBuildRepository(**checkpoint["target"]) != selected:
                raise DomainError("SOURCE_CONFLICT", 409, "本轮 Windows 构建仓配置已变更")
            if "job_id" in checkpoint:
                recovered = self._recover_verified(db, project_id, checkpoint)
                if recovered is not None:
                    return recovered
            snapshot = self.github.network_snapshot(db, project_id)
            project_slug = project.slug

        attempt_seconds = self.settings.hosted_build_deadline_seconds
        # Allow a full attempt plus retry time, measured from the first READY receipt.
        collection_window = min(2 * attempt_seconds, MAX_COLLECTION_WINDOW_SECONDS)
        attempt_deadline = None

        def check_collection_window():
            ready_at = checkpoint.get("ready_at")
            if ready_at is not None and time.time() >= ready_at + collection_window:
                raise DomainError("BUILD_INVALID", 409, "Actions 制品收取窗口已超时")

        def check_wait_deadline():
            if "ready_at" in checkpoint:
                check_collection_window()
            else:
                self._check_deadline(checkpoint)

        def begin_collection():
            # Persist the first validated READY time before starting any download.
            nonlocal checkpoint, attempt_deadline
            if "ready_at" not in checkpoint:
                with write_transaction(self.sessions) as db:
                    current = authorize_run(db)
                    self.delivery.authorize_receipt(db, project_id, destination)
                    authorize_target(db.get(Project, project_id), selected, destination)
                    if current.spec.get(self.checkpoint_key) != checkpoint:
                        raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建任务锁已变化")
                    checkpoint = {**checkpoint, "ready_at": self._check_deadline(checkpoint)}
                    current.spec = {**current.spec, self.checkpoint_key: checkpoint}
            check_collection_window()
            attempt_deadline = time.monotonic() + attempt_seconds

        def check_collection_budget():
            check_collection_window()
            if attempt_deadline is not None and time.monotonic() >= attempt_deadline:
                raise DomainError(
                    "NETWORK_UNAVAILABLE", 503, "Actions 制品收取已超时", retryable=True
                )

        def guard():
            with self.sessions() as db:
                current = authorize_run(db)
                self.delivery.authorize_receipt(db, project_id, destination)
                authorize_target(db.get(Project, project_id), selected, destination)
                if current.spec.get(self.checkpoint_key) != checkpoint:
                    raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建任务锁已变化")
                check_collection_budget()

        def authorize(db, job):
            current = authorize_run(db)
            self.delivery.authorize_receipt(db, project_id, destination)
            authorize_target(db.get(Project, project_id), selected, destination)
            if (
                current.spec.get(self.checkpoint_key) != checkpoint
                or job.id != checkpoint.get("job_id")
                or job.project_id != project_id
            ):
                raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建任务锁已变化")
            check_collection_budget()

        service = WindowsBuild(
            self.github.client(snapshot),
            self.settings,
            selected,
            self.collection,
            **({"platform": self.platform} if self.platform != "windows" else {}),
        )
        if getattr(self.settings, "windows_public_acceptance_repo_id", None) is not None:
            service.public_scope = (project_id, run_id)
        is_cloud_target = shared or destination[0].startswith("cloud:")
        source_ids = set() if is_cloud_target else {commit["github_repo_id"]}
        if "submitted" not in checkpoint:
            frozen = spec.get("frozen_catalogs")
            if "patch_lock" not in commit and (not frozen or digest(frozen) != frozen_digest):
                raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建译文摘要不一致")
            head, version = spec["source_head"], checkpoint["version"]
            if "patch_lock" in commit:
                patch = spec.get("translation_patch")
                if parent_id := spec.get("shared_run_id"):
                    with self.sessions() as db:
                        parent = db.get(Run, parent_id)
                        if parent is None or parent.project_id != project_id:
                            raise DomainError("SOURCE_CONFLICT", 409, "共享候选工作不存在")
                        if patch is None:
                            patch = parent.spec.get("translation_patch")
                if (
                    self.platform == "windows"
                    and checkpoint.get("candidate_policy")
                    and patch is not None
                ):
                    policy = checkpoint["candidate_policy"]
                    lock = commit["patch_lock"]
                    try:
                        raw_patch = base64.b64decode(patch or "", validate=True)
                    except (ValueError, binascii.Error):
                        raw_patch = b""
                    if hashlib.sha256(raw_patch).hexdigest() == lock.get("patch_sha256"):
                        if self.release_source is not None:
                            with self.release_source.open(
                                project_id,
                                spec["upstream_release_id"],
                                head,
                                guard,
                                by_sha=True,
                                paths=(),
                            ) as repo:
                                upgraded = upgrade_windows_patch(
                                    patch,
                                    policy,
                                    repo=repo,
                                    head=head,
                                    timestamp=lock["timestamp"],
                                    guard=guard,
                                    settings=self.settings,
                                    snapshot_policy=lock.get("snapshot_policy"),
                                )
                        else:
                            upgraded = upgrade_windows_patch(
                                patch,
                                policy,
                                settings=self.settings,
                                snapshot_policy=lock.get("snapshot_policy"),
                            )
                    else:
                        upgraded = None
                    if upgraded is not None:
                        new_patch, new_patch_sha256, new_candidate_sha = upgraded
                        patch = new_patch
                        commit = {
                            **commit,
                            **(
                                {"candidate_sha": new_candidate_sha}
                                if new_candidate_sha is not None
                                else {}
                            ),
                            "patch_lock": {**lock, "patch_sha256": new_patch_sha256},
                        }
                        with write_transaction(self.sessions) as db:
                            current = authorize_run(db)
                            current.spec = {
                                **current.spec,
                                "shared_candidate": commit,
                                "translation_patch": patch,
                            }
                submitted = service.stage_patch(
                    commit,
                    patch,
                    version=version,
                    run_id=run_id,
                    source_ids=source_ids,
                    guard=guard,
                )
            else:
                with self.release_source.open(
                    project_id, spec["upstream_release_id"], head, guard
                ) as repo:
                    submitted = service.submit(
                        repo,
                        head,
                        frozen,
                        timestamp,
                        version=version,
                        run_id=run_id,
                        source_ids=source_ids,
                        guard=guard,
                        explicit_dispatch=True,
                        candidate_policy=checkpoint.get("candidate_policy"),
                    )
            with write_transaction(self.sessions) as db:
                current = authorize_run(db)
                self.delivery.authorize_receipt(db, project_id, destination)
                if current.spec[self.checkpoint_key] != checkpoint:
                    raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建任务锁已变化")
                job = self.builds.create(
                    db,
                    project_id,
                    version,
                    self.platform,
                    build_arches(self.settings.toolchains)[self.platform],
                    submitted["candidate_sha"],
                    digest(
                        {
                            "workflow": render_hosted_workflow(
                                self.platform, self.settings.toolchains
                            )
                        }
                    ),
                    BUILD_KINDS[self.platform],
                )
                job.state = "RUNNING"  # The generic manual build endpoint cannot take this job.
                current.spec = {
                    **current.spec,
                    self.checkpoint_key: {
                        **checkpoint,
                        "submitted": submitted,
                        "job_id": job.id,
                        "expires_at": self.submission_deadline(),
                    },
                }
            return {"state": "WAITING"}

        submitted = checkpoint["submitted"]
        if submitted.get("trigger") == "dispatch" and "dispatch_plan" not in submitted:
            self._check_deadline(checkpoint)
            plan = service.prepare_dispatch(source_ids, guard)
            if plan is None:
                return {"state": "WAITING"}
            plan["update_inputs"] = build_update_inputs(
                self.settings, self.platform, project_slug, project_id, checkpoint["version"]
            )
            original = checkpoint

            def authorize_send():
                nonlocal checkpoint, submitted
                with write_transaction(self.sessions) as db:
                    current = authorize_run(db)
                    self.delivery.authorize_receipt(db, project_id, destination)
                    self._check_deadline(checkpoint)
                    if current.spec[self.checkpoint_key] != original:
                        raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建任务锁已变化")
                    sent = {**plan, "send_started_at": int(time.time())}
                    submitted = {**submitted, "dispatch_plan": sent}
                    checkpoint = {
                        **original,
                        "submitted": submitted,
                        "expires_at": sent["send_started_at"]
                        + self.settings.hosted_build_deadline_seconds,
                    }
                    current.spec = {**current.spec, self.checkpoint_key: checkpoint}

            def rejected():
                with write_transaction(self.sessions) as db:
                    current = authorize_run(db)
                    self.delivery.authorize_receipt(db, project_id, destination)
                    if current.spec[self.checkpoint_key] != checkpoint:
                        raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建任务锁已变化")
                    current.spec = {**current.spec, self.checkpoint_key: original}

            service.dispatch(
                submitted, plan, source_ids, guard, authorize_send=authorize_send, rejected=rejected
            )
            return {"state": "WAITING"}
        check_wait_deadline()
        try:
            result = service.collect(
                submitted,
                job_id=checkpoint["job_id"],
                source_ids=source_ids,
                guard=guard,
                authorize=authorize,
                begin_collection=begin_collection,
            )
        except DomainError as error:
            if error.retryable:
                check_wait_deadline()
            raise
        if result["state"] != "VERIFIED":
            check_wait_deadline()
        if (
            "ready_at" not in checkpoint
            and result["state"] == "FAILED"
            and result.get("conclusion") in {"startup_failure", "timed_out"}
            and (submitted.get("dispatch_plan") or {}).get("dispatch_id")
            and not checkpoint.get("retry_of")
        ):
            # The prior runner is terminal. A new dispatch ID distinguishes the retry
            # even when the commit, workflow and version all remain the same.
            with write_transaction(self.sessions) as db:
                current = authorize_run(db)
                self.delivery.authorize_receipt(db, project_id, destination)
                self._check_deadline(checkpoint)
                if current.spec[self.checkpoint_key] != checkpoint:
                    raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建任务锁已变化")
                pending = dict(submitted)
                pending.pop("dispatch_plan")
                current.spec = {
                    **current.spec,
                    self.checkpoint_key: {
                        **checkpoint,
                        "submitted": pending,
                        "retry_of": result["actions_run_id"],
                    },
                }
            return {"state": "WAITING"}
        if result["state"] == "WAITING" and result.get("workflow_id") is not None:
            with write_transaction(self.sessions) as db:
                current = authorize_run(db)
                self.delivery.authorize_receipt(db, project_id, destination)
                check_wait_deadline()
                if (
                    current.spec[self.checkpoint_key] != checkpoint
                    or submitted.get("workflow_id") is not None
                ):
                    raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建工作流身份已锁定")
                current.spec = {
                    **current.spec,
                    self.checkpoint_key: {
                        **checkpoint,
                        "submitted": {**submitted, "workflow_id": result["workflow_id"]},
                    },
                }
        return result

    def submission_deadline(self):
        return int(time.time()) + self.settings.hosted_build_deadline_seconds

    @staticmethod
    def _check_deadline(checkpoint):
        now = int(time.time())
        if checkpoint["expires_at"] <= now:
            raise DomainError("BUILD_INVALID", 409, "Windows 构建等待已超时")
        return now

    def _recover_verified(self, db, project_id, checkpoint):
        job = db.get(BuildJob, checkpoint["job_id"])
        submitted = checkpoint["submitted"]
        release = versioning.require(db, project_id, checkpoint["version"], self.platform)
        candidate_sha = submitted["candidate_sha"]
        if (
            job is None
            or job.project_id != project_id
            or job.release_id != release.id
            or job.candidate_sha != candidate_sha
            or (job.platform, job.arch, job.kind)
            != (
                self.platform,
                build_arches(self.settings.toolchains)[self.platform],
                BUILD_KINDS[self.platform],
            )
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "已保存的 Windows 构建与本轮不一致")
        if job.state != "VERIFIED":
            return None
        result = job.result_json or {}
        entries = result.get("artifacts", [])
        evidence = result.get("actions") or {}
        dispatch = submitted.get("dispatch_plan") or {}
        if (
            len(entries) != 1
            or evidence.get("candidate_sha") != candidate_sha
            or (
                dispatch.get("dispatch_id")
                and any(
                    evidence.get(key) != dispatch[key] for key in ("workflow_sha", "dispatch_id")
                )
            )
        ):
            raise DomainError("ARTIFACT_MISMATCH", 409, "缺少已验收的 Windows 构建回执")
        entry = entries[0]
        artifact = db.get(Artifact, entry.get("artifact_id"))
        if (
            artifact is None
            or artifact.project_id != project_id
            or artifact.release_id != release.id
            or artifact.candidate_sha != candidate_sha
            or artifact.kind != BUILD_KINDS[self.platform]
            or (artifact.sha256, artifact.size) != (entry.get("sha256"), entry.get("size"))
            or entry.get("logical_name") != output_name(self.platform, checkpoint["version"])
        ):
            raise DomainError("ARTIFACT_MISMATCH", 409, "本地 Windows 构建制品与回执不一致")
        return {"job_id": job.id, "state": "VERIFIED", "artifacts": entries}
