"""Windows build handoff against an explicitly configured dedicated repository."""

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import quote
from uuid import uuid4

from l10n_platform.adapters.github.actions import GithubWindowsActions
from l10n_platform.adapters.github.build_repository import (
    PREVIOUS_DISPATCH_BLOBS,
    PREVIOUS_WORKFLOWS,
    WORKFLOW_PATHS,
    check_build_repository,
    register_dispatch_workflow,
    trusted_workflows,
)
from l10n_platform.adapters.github.trusted_hosted_workflow import (
    ARTIFACT_NAMES,
    render_hosted_workflow,
)
from l10n_platform.adapters.github.trusted_snapshot import snapshot_policy
from l10n_platform.adapters.github.trusted_windows_workflow import WORKFLOW_PATH
from l10n_platform.adapters.github.workflow_ref import trusted_workflow_tag
from l10n_platform.adapters.sources.git_https import GitHttpsSource
from l10n_platform.adapters.updates.android_source import AndroidUpdateConfig
from l10n_platform.application.candidate_commit import WINDOWS_PACKAGER_LIMITS, write_candidate
from l10n_platform.domain.errors import DomainError
from l10n_platform.release.service import ReleaseService, public_base
from l10n_platform.toolchains import default_toolchains


def build_update_inputs(settings, platform, slug, project_id, version):
    if platform == "web":
        return {}
    root = f"{public_base(settings)}/api/public/v1/projects/{quote(slug, safe='')}"
    if platform in {"windows", "linux"}:
        return {"update_url": f"{root}/updates/{platform}"}
    if platform != "android":
        raise DomainError("CONFIG_INVALID", 409, "不支持的托管构建平台")
    from l10n_platform.policies import resolve_channel_arch

    toolchains = getattr(settings, "toolchains", None) or default_toolchains()
    android_arch = resolve_channel_arch(settings, "android")
    config = AndroidUpdateConfig(
        f"{root}/channels/android/{android_arch}/stable.json",
        public_key_pem=ReleaseService(None, settings, None).public_key_pem().decode(),
        project_id=project_id,
        build_version=version,
        toolchains=toolchains,
    ).validate()
    return {
        "update_url": config.channel_url,
        "update_public_key": config.public_key_pem,
        "update_project_id": config.project_id,
    }


@dataclass(frozen=True)
class WindowsBuildRepository:
    owner: str
    name: str
    repository_id: int
    installation_id: int
    public: bool = False
    branch: str | None = None
    multi_platform: bool = False


class WindowsBuild:
    def __init__(
        self,
        client,
        settings,
        target,
        collection,
        *,
        source_factory=GitHttpsSource,
        platform="windows",
    ):
        self.client, self.settings, self.target = client, settings, target
        self.collection, self.source_factory = collection, source_factory
        self.public_scope = None
        self.platform = platform

    @property
    def workflow_path(self):
        # Old per-platform targets used the Windows filename for all templates.
        return (
            WORKFLOW_PATHS[self.platform]
            if self.target.branch or self.target.multi_platform
            else WORKFLOW_PATH
        )

    def _authorize(self, source_repository_ids, guard, *, submitting, dispatch=False):
        guard()
        target = self.target
        if target.repository_id in source_repository_ids:
            raise DomainError("CONFIG_INVALID", 409, "Windows 构建仓不可复用源码或镜像仓")
        permissions = {"contents": "read", "actions": "read"}
        if submitting:
            permissions.update(contents="write", workflows="write")
        if submitting and dispatch:
            permissions.update(actions="write", administration="write")
        approved_repository = getattr(self.settings, "windows_public_acceptance_repo_id", None)
        acceptance = approved_repository == target.repository_id
        allow_public = target.public or acceptance
        if acceptance:
            approved_scope = (
                getattr(self.settings, "windows_public_acceptance_project_id", None),
                getattr(self.settings, "windows_public_acceptance_run_id", None),
            )
            if None in approved_scope or self.public_scope != approved_scope:
                raise DomainError("DESTINATION_DENIED", 409, "公开构建仓仅允许已批准的验收运行")
        token = self.client.verify_repository(
            target.owner,
            target.name,
            target.repository_id,
            target.installation_id,
            self.client.installation_token(self.settings),
            permissions=permissions,
            **({"allow_public": True} if allow_public else {}),
        )
        repo = f"{target.owner}/{target.name}"
        multiple = bool(target.branch or target.multi_platform)
        preflight = check_build_repository(
            self.client,
            repo,
            token,
            settings=self.settings,
            repository_id=target.repository_id,
            source_repository_ids=source_repository_ids,
            allow_dispatch=dispatch or multiple,
            allow_public=allow_public,
            require_public=target.public,
            workflow=render_hosted_workflow(self.platform, self.settings.toolchains),
            workflow_path=self.workflow_path,
            previous_blobs=(
                PREVIOUS_WORKFLOWS[self.workflow_path]
                if multiple
                else PREVIOUS_DISPATCH_BLOBS
                | PREVIOUS_WORKFLOWS[WORKFLOW_PATHS[self.platform]]
                | {
                    blob
                    for key in (self.platform, WORKFLOW_PATHS[self.platform], self.workflow_path)
                    for blob in (getattr(self.settings, "legacy_workflow_blobs", None) or {}).get(
                        key, ()
                    )
                }
            ),
            trusted_workflows=trusted_workflows(self.settings.toolchains) if multiple else None,
        )
        guard()
        return repo, token, preflight

    def prepare_dispatch(self, source_ids, guard):
        repo, token, preflight = self._authorize(source_ids, guard, submitting=True, dispatch=True)
        if not preflight["dispatch_registered"]:
            register_dispatch_workflow(
                self.client,
                repo,
                token,
                preflight,
                guard=guard,
                workflow=render_hosted_workflow(self.platform, self.settings.toolchains),
                workflow_path=self.workflow_path,
            )
            return None  # Read back the reviewed template and workflow ID on a fresh tick.
        if not preflight.get("workflow_id"):
            return None
        head = preflight["default_branch_sha"]
        tag = trusted_workflow_tag(
            self.client, repo, token, head, create=True, guard=guard, settings=self.settings
        )
        return {
            "ref": tag,
            "workflow_sha": head,
            "workflow_id": preflight["workflow_id"],
            "dispatch_id": uuid4().hex,
        }

    def dispatch(self, submitted, plan, source_ids, guard, *, authorize_send, rejected):
        repo, token, preflight = self._authorize(source_ids, guard, submitting=True, dispatch=True)
        if (
            not preflight["dispatch_registered"]
            or preflight.get("workflow_id") != plan["workflow_id"]
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "受信 Windows 工作流已变化")
        tag = trusted_workflow_tag(
            self.client,
            repo,
            token,
            plan["workflow_sha"],
            create=False,
            guard=guard,
            settings=self.settings,
        )
        if tag != plan["ref"]:
            raise DomainError("SOURCE_CONFLICT", 409, "受信 Windows 工作流标签已变化")
        guard()
        authorize_send()
        response = self.client.network.request(
            "POST",
            f"{self.settings.github_api_base_url}/repos/{repo}/actions/workflows/{plan['workflow_id']}/dispatches",
            token=token,
            json={
                "ref": plan["ref"],
                "inputs": {
                    "candidate_sha": submitted["candidate_sha"],
                    "installer_version": submitted["installer_version"],
                    "dispatch_id": plan["dispatch_id"],
                    **plan["update_inputs"],
                    **(
                        {"patch_lock": json.dumps(submitted["patch_lock"], separators=(",", ":"))}
                        if "patch_lock" in submitted
                        else {}
                    ),
                },
            },
        )
        try:
            self.client.check(response, settings=self.settings)
        except DomainError as error:
            if error.code == "RATE_LIMITED":
                rejected()
            raise
        guard()

    def stage_patch(self, commit, encoded_patch, *, version, run_id, source_ids, guard):
        lock = commit["patch_lock"]
        try:
            patch = base64.b64decode(encoded_patch or "", validate=True)
        except (ValueError, binascii.Error):
            raise DomainError("SOURCE_CONFLICT", 409, "补丁编码与冻结回执不一致") from None
        policy = lock.get("snapshot_policy", snapshot_policy())
        if (
            not 0 < len(patch) <= policy["max_patch_bytes"]
            or hashlib.sha256(patch).hexdigest() != lock["patch_sha256"]
            or lock["source_sha"] != commit["source_head"]
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "补丁与冻结回执不一致")
        if self.public_scope is not None and self.public_scope[1] != run_id:
            raise DomainError("DESTINATION_DENIED", 409, "公开验收候选运行身份不符")
        repo, token, preflight = self._authorize(source_ids, guard, submitting=True, dispatch=True)
        transport = self.source_factory(
            self.settings.workspace_root,
            self.client.network,
            settings=self.settings,
            guard=guard,
        )
        patch_commit, ref = transport.push_patch(
            f"https://github.com/{repo}.git", token, run_id, patch, lock["timestamp"]
        )
        guard()
        return {
            "repository_id": self.target.repository_id,
            "candidate_sha": commit["candidate_sha"],
            "candidate_ref": ref,
            "installer_version": version,
            "workflow_id": preflight.get("workflow_id"),
            "trigger": "dispatch",
            "patch_lock": {**lock, "patch_commit": patch_commit, "patch_ref": ref},
        }

    def submit(
        self,
        directory,
        head,
        catalogs,
        timestamp,
        *,
        version,
        run_id,
        source_ids,
        guard,
        explicit_dispatch=False,
        candidate_policy=None,
    ):
        if self.target.branch:
            raise DomainError("DESTINATION_DENIED", 409, "共享构建仓只接受译文补丁交付")
        if candidate_policy not in (None, *WINDOWS_PACKAGER_LIMITS):
            raise DomainError("CONFIG_INVALID", 409, "Windows 候选生成规则不可用")
        repo, token, preflight = self._authorize(
            source_ids, guard, submitting=True, dispatch=explicit_dispatch
        )
        candidate = write_candidate(
            directory,
            head,
            catalogs,
            timestamp,
            guard=guard,
            windows_version=None if explicit_dispatch else version,
            strip_workflows=explicit_dispatch,
            windows_packager_policy=candidate_policy if explicit_dispatch else None,
            settings=self.settings,
        )
        source = self.source_factory(
            self.settings.workspace_root,
            self.client.network,
            settings=self.settings,
            guard=guard,
        )
        if self.public_scope is not None and self.public_scope[1] != run_id:
            raise DomainError("DESTINATION_DENIED", 409, "公开验收候选运行身份不符")
        ref = source.push_candidate(
            directory, f"https://github.com/{repo}.git", token, run_id, candidate
        )
        guard()
        return {
            "repository_id": self.target.repository_id,
            "candidate_sha": candidate,
            "candidate_ref": ref,
            "installer_version": version,
            "workflow_id": preflight.get("workflow_id"),
            **({"trigger": "dispatch"} if explicit_dispatch else {}),
        }

    def collect(self, submitted, *, job_id, source_ids, guard, authorize, begin_collection=None):
        if submitted.get("repository_id") != self.target.repository_id:
            raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建仓库与提交回执不一致")
        plan = submitted.get("dispatch_plan")
        _, token, preflight = self._authorize(
            source_ids, guard, submitting=False, dispatch=plan is not None
        )
        pinned = plan["workflow_id"] if plan else submitted.get("workflow_id")
        if plan and not (
            preflight["dispatch_registered"] or preflight.get("dispatch_upgrade_allowed")
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "受信 Windows 工作流引用已变化")
        observed = preflight.get("workflow_id")
        if pinned is None:
            # The worker must persist the first observed ID before looking up a run.
            return {"state": "WAITING", **({"workflow_id": observed} if observed else {})}
        if type(pinned) is not int or pinned != observed:
            raise DomainError("SOURCE_CONFLICT", 409, "Windows 构建工作流身份已变化")
        target = self.target
        actions = GithubWindowsActions(
            self.client,
            target.owner,
            target.name,
            target.repository_id,
            pinned,
            token,
            settings=self.settings,
            dispatch={**plan, "version": submitted["installer_version"]} if plan else None,
            **(
                {"artifact_name": ARTIFACT_NAMES[self.platform]}
                if self.platform != "windows"
                else {}
            ),
        )
        return self.collection.collect(
            actions,
            job_id=job_id,
            ref=submitted["candidate_ref"],
            candidate_sha=submitted["candidate_sha"],
            version=submitted["installer_version"],
            guard=guard,
            authorize=authorize,
            begin_collection=begin_collection,
        )
