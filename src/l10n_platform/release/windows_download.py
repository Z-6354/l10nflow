"""Publish a verified Windows installer for website downloads, never for auto-update."""

import time

from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_KINDS,
    output_name,
)
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import retention, versioning
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import Artifact, BuildJob, Project, Release
from l10n_platform.toolchains import build_arches, default_toolchains


def download_record(release):
    lock = release.release_lock or {}
    return lock.get("hosted_download") or lock.get("windows_download")


def website_only(release):
    lock = release.release_lock or {}
    return lock.get("delivery_intent") in {
        "windows_website",
        "web_website",
        "linux_website",
        "catalog_website",
    } or bool(download_record(release))


def stage(db, run, build_result, *, platform="windows", toolchains=None):
    toolchains = toolchains or default_toolchains()
    checkpoint = run.spec.get(f"{platform}_build") or {}
    job = db.get(BuildJob, checkpoint.get("job_id")) if checkpoint.get("job_id") else None
    submitted = checkpoint.get("submitted") or {}
    if (
        job is None
        or job.project_id != run.project_id
        or job.state != "VERIFIED"
        or job.id != build_result.get("job_id")
        or job.candidate_sha != submitted.get("candidate_sha")
        or (job.platform, job.arch, job.kind)
        != (platform, build_arches(toolchains)[platform], BUILD_KINDS[platform])
    ):
        raise DomainError("BUILD_INVALID", 409, "缺少本轮已验收的 Windows 构建")
    release = db.get(Release, job.release_id)
    data = job.result_json or {}
    entries = data.get("artifacts") or []
    actions = data.get("actions") or {}
    dispatch = submitted.get("dispatch_plan") or {}
    if (
        release is None
        or release.project_id != run.project_id
        or (release.release_lock or {}).get("delivery_intent") != f"{platform}_website"
        or len(entries) != 1
    ):
        raise DomainError("ARTIFACT_MISMATCH", 409, "本轮 Windows 发行缺少唯一制品")
    info = entries[0]
    record = {
        "artifact_id": info.get("artifact_id"),
        "sha256": info.get("sha256"),
        "name": output_name(platform, release.version),
        **({"kind": BUILD_KINDS[platform]} if platform != "windows" else {}),
        "candidate_sha": job.candidate_sha,
    }
    if (
        release.version != checkpoint.get("version")
        or info.get("logical_name") != record["name"]
        or actions.get("candidate_sha") != job.candidate_sha
        or (
            dispatch.get("dispatch_id")
            and any(actions.get(key) != dispatch[key] for key in ("workflow_sha", "dispatch_id"))
        )
    ):
        raise DomainError("SOURCE_CONFLICT", 409, "Windows 发行与构建锁不一致")
    lock = dict(release.release_lock or {})
    key = "windows_download" if platform == "windows" else "hosted_download"
    if lock.get(key) not in (None, record):
        raise DomainError("SOURCE_CONFLICT", 409, "Windows 下载发行已经锁定其他制品")
    if release.state not in {"RESERVED", "PUBLISHED"} or (
        release.state == "PUBLISHED" and lock.get(key) != record
    ):
        raise DomainError("PRECONDITION_FAILED", 409, "此发行不可暂存为 Windows 下载")
    artifact = _artifact(db, release, record)
    if release.state == "RESERVED":
        artifact.stage, artifact.visibility = "final", "private"
        release.source_sha = versioning.upstream_sha(run)
        release.release_lock = {**lock, key: record}
        if platform == "web":
            release.release_lock = {**release.release_lock, "web_deploy_run_id": run.id}
        if dispatch.get("dispatch_id"):
            release.release_lock = {
                **release.release_lock,
                f"{platform}_build_provenance": {
                    "candidate_sha": job.candidate_sha,
                    "workflow_sha": actions["workflow_sha"],
                    "dispatch_id": actions["dispatch_id"],
                    "actions_run_id": actions["actions_run_id"],
                },
            }
    return release, artifact


def _artifact(db, release, record):
    artifact = db.get(Artifact, record["artifact_id"]) if record.get("artifact_id") else None
    if (
        artifact is None
        or artifact.release_id != release.id
        or artifact.project_id != release.project_id
        or artifact.kind != record.get("kind", "installer")
        or artifact.sha256 != record.get("sha256")
        or artifact.candidate_sha != record.get("candidate_sha")
    ):
        raise DomainError("ARTIFACT_MISMATCH", 409, "本轮构建制品与发行锁不一致")
    return artifact


def publish(db, release, artifact_ids, *, actor, retention_count, download_lease_seconds):
    lock = release.release_lock or {}
    record = download_record(release)
    if not record or set(artifact_ids) != {record["artifact_id"]}:
        raise DomainError("ARTIFACT_MISMATCH", 409, "请选择此发行锁定的制品")
    if release.state == "PUBLISHED":
        return
    project = db.get(Project, release.project_id)
    if project is None or not project.enabled or project.page_visibility != "public":
        raise DomainError("CONFIG_BLOCKED", 409, "需要先启用并公开客户项目页")
    artifact = _artifact(db, release, record)
    if release.state != "RESERVED" or artifact.stage != "final" or not release.source_sha:
        raise DomainError("PRECONDITION_FAILED", 409, "网页下载发行尚未就绪")
    artifact.visibility = "public"
    release.state, release.published_at = "PUBLISHED", int(time.time())
    release.release_lock = {**lock, "artifact_ids": [artifact.id], "artifacts": [artifact.sha256]}
    audit(
        db,
        actor,
        "WINDOWS_DOWNLOAD_PUBLISHED" if "windows_download" in lock else "HOSTED_DOWNLOAD_PUBLISHED",
        release.id,
        project.id,
        {"version": release.version, "candidate_sha": artifact.candidate_sha},
    )
    db.flush()
    retention.enforce(
        db,
        project.id,
        retention.effective_count(db, project.id, retention_count),
        protect={release.id},
        download_lease_seconds=download_lease_seconds,
    )
