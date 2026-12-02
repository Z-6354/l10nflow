import hashlib
import re
import time

from sqlalchemy import select

from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_KINDS,
    output_name,
)
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.storage.models import BuildJob, Project, Release, Run
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.toolchains import build_arches

SHA = re.compile(r"^[0-9a-f]{40}$")
PLATFORMS = {"web", "windows", "android", "linux"}
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class MissingRunner:
    """Real runners are deployment inputs; until configured builds stay blocked."""

    def submit(self, job):
        raise DomainError("CAPABILITY_MISSING", 409, "构建 runner 尚未配置")

    def reconcile(self, ref):
        raise DomainError("CAPABILITY_MISSING", 409, "构建 runner 尚未配置")


class FixtureRunner:
    """Deterministic local runner used only by isolated tests."""

    def __init__(self):
        self.results = {}

    def submit(self, job):
        return f"fixture:{job['id']}"

    def reconcile(self, ref):
        job_id = ref.split(":", 1)[1]
        return self.results[job_id]


class BuildService:
    def __init__(self, sessions, store, settings, runner=None):
        self.sessions, self.store, self.settings = sessions, store, settings
        self.runner = runner or MissingRunner()

    def create(
        self,
        db,
        project_id,
        release_version,
        platform,
        arch,
        candidate_sha,
        toolchain_digest,
        kind="web_bundle",
        *,
        release_id=None,
    ):
        if db.get(Project, project_id) is None:
            raise DomainError("NOT_FOUND", 404, "项目不存在")
        if platform not in PLATFORMS or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", arch):
            raise DomainError("CONFIG_INVALID", 422, "构建平台或架构无效")
        if not SHA.fullmatch(candidate_sha):
            raise DomainError("SOURCE_INVALID", 409, "候选提交无效")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", toolchain_digest):
            raise DomainError("CONFIG_INVALID", 422, "工具链摘要无效")
        release = versioning.require(
            db, project_id, release_version, platform, release_id=release_id
        )
        now = int(time.time())
        job = BuildJob(
            project_id=project_id,
            release_id=release.id,
            platform=platform,
            arch=arch,
            candidate_sha=candidate_sha,
            toolchain_digest=toolchain_digest,
            kind=kind,
            state="PENDING",
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        db.add(job)
        db.flush()
        return job

    def _fail(self, job_id, code):
        with write_transaction(self.sessions) as db:
            job = db.get(BuildJob, job_id)
            job.state, job.updated_at = "FAILED", int(time.time())
            job.result_json = {"error": code}

    def run(self, job_id):
        with write_transaction(self.sessions) as db:
            job = db.get(BuildJob, job_id)
            if job is None:
                raise DomainError("NOT_FOUND", 404, "构建任务不存在")
            if job.state in ("VERIFIED", "RUNNING"):
                raise DomainError("PRECONDITION_FAILED", 409, "构建任务不可重复执行")
            # A failed hosted build can share its reservation with a new run. Replay
            # must go through the scheduler's checkpoint and lease, never the generic runner.
            checkpoint_job = Run.spec[f"{job.platform}_build"]["job_id"].as_string()
            if db.scalar(
                select(Run.id)
                .where(Run.project_id == job.project_id, checkpoint_job == job.id)
                .limit(1)
            ):
                raise DomainError("PRECONDITION_FAILED", 409, "托管构建任务需通过本地化运行重试")
            job.state, job.attempts = "RUNNING", job.attempts + 1
            job.updated_at = int(time.time())
            snapshot = {
                "id": job.id,
                "project_id": job.project_id,
                "release_id": job.release_id,
                "platform": job.platform,
                "arch": job.arch,
                "candidate_sha": job.candidate_sha,
                "toolchain_digest": job.toolchain_digest,
                "kind": job.kind,
            }
        try:
            ref = self.runner.submit(snapshot)
            result = self.runner.reconcile(ref)
            return self._verify(snapshot, result)
        except DomainError as error:
            self._fail(job_id, error.code)
            raise
        except Exception:
            self._fail(job_id, "BUILD_INVALID")
            raise DomainError("BUILD_INVALID", 409, "构建执行失败或结果格式无效") from None

    def ingest_windows_installer(self, job_id, source, installer, receipt, *, authorize):
        return self.ingest_actions_output(
            job_id, source, installer, receipt, platform="windows", authorize=authorize
        )

    def ingest_actions_output(self, job_id, source, installer, receipt, *, platform, authorize):
        """Record a verified Actions installer privately; this never publishes a release."""
        actions_run_id, artifact_id = receipt.get("actions_run_id"), receipt.get("artifact_id")
        archive_digest = receipt.get("archive_digest")
        name, sha, size = (installer.get(key) for key in ("logical_name", "sha256", "size"))
        if (
            type(actions_run_id) is not int
            or actions_run_id <= 0
            or type(artifact_id) is not int
            or artifact_id <= 0
            or not isinstance(name, str)
            or not SAFE_NAME.fullmatch(name)
            or not isinstance(archive_digest, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", archive_digest)
            or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha)
            or type(size) is not int
            or size <= 0
        ):
            raise DomainError("BUILD_INVALID", 409, "Windows 制品回执无效")
        identity = {
            "actions_run_id": actions_run_id,
            "actions_artifact_id": artifact_id,
            "candidate_sha": receipt.get("candidate_sha"),
            "archive_digest": archive_digest,
        }

        if "workflow_sha" in receipt:
            workflow_sha = receipt["workflow_sha"]
            if not isinstance(workflow_sha, str) or not SHA.fullmatch(workflow_sha):
                raise DomainError("BUILD_INVALID", 409, "Windows 工作流提交无效")
            identity["workflow_sha"] = workflow_sha

        if "dispatch_id" in receipt:
            dispatch_id = receipt["dispatch_id"]
            if not isinstance(dispatch_id, str) or not re.fullmatch(r"[0-9a-f]{32}", dispatch_id):
                raise DomainError("BUILD_INVALID", 409, "Windows 构建触发标识无效")
            identity["dispatch_id"] = dispatch_id

        def check_job(db):
            row = db.get(BuildJob, job_id)
            if row is None:
                raise DomainError("NOT_FOUND", 404, "构建任务不存在")
            if (
                (row.platform, row.arch, row.kind)
                != (
                    platform,
                    build_arches(self.settings.toolchains)[platform],
                    BUILD_KINDS[platform],
                )
                or row.release_id is None
                or receipt.get("state") != "READY"
                or receipt.get("candidate_sha") != row.candidate_sha
            ):
                raise DomainError("BUILD_INVALID", 409, "Windows 制品与锁定构建不一致")
            authorize(db, row)
            release = db.get(Release, row.release_id)
            if release is None or name != output_name(platform, release.version):
                raise DomainError("BUILD_INVALID", 409, "构建制品文件名与发行版本不一致")
            if row.state == "VERIFIED":
                previous = row.result_json or {}
                existing = previous.get("artifacts", [])
                if (
                    previous.get("actions") == identity
                    and len(existing) == 1
                    and all(
                        existing[0].get(key) == installer.get(key)
                        for key in ("logical_name", "sha256", "size")
                    )
                ):
                    return row, {"job_id": row.id, "state": row.state, "artifacts": existing}
                raise DomainError("ARTIFACT_MISMATCH", 409, "已验收构建的制品不可替换")
            if row.state not in {"PENDING", "RUNNING"}:
                raise DomainError("PRECONDITION_FAILED", 409, "构建任务不可接收制品")
            return row, None

        with write_transaction(self.sessions) as db:
            _, verified = check_job(db)
            if verified is not None:
                return verified
        with (
            self.store.prepare_stream(source, (size, sha)) as prepared,
            write_transaction(self.sessions) as db,
        ):
            row, verified = check_job(db)
            if verified is not None:
                return verified
            artifact = self.store.install_prepared(
                db,
                prepared,
                row.project_id,
                BUILD_KINDS[platform],
                release_id=row.release_id,
                visibility="private",
                stage="unsigned",
                candidate_sha=row.candidate_sha,
            )
            descriptors = [
                {"artifact_id": artifact.id, "logical_name": name, "sha256": sha, "size": size}
            ]
            row.state, row.updated_at = "VERIFIED", int(time.time())
            row.result_json = {"actions": identity, "artifacts": descriptors}
            return {"job_id": row.id, "state": row.state, "artifacts": descriptors}

    def _verify(self, job, result):
        try:
            valid = (
                result.get("status") == "success"
                and result.get("job_id") == job["id"]
                and result.get("candidate_sha") == job["candidate_sha"]
                and result.get("toolchain_digest") == job["toolchain_digest"]
                and isinstance(result.get("unsigned_artifacts"), list)
                and result["unsigned_artifacts"]
                and isinstance(result.get("contents"), dict)
            )
        except AttributeError:
            valid = False
        if not valid:
            self._fail(job["id"], "BUILD_INVALID")
            raise DomainError("BUILD_INVALID", 409, "构建结果与任务不一致")
        stored = []
        with write_transaction(self.sessions) as db:
            for declared in result["unsigned_artifacts"]:
                name = declared.get("logical_name", "")
                data = result["contents"].get(name)
                if (
                    not SAFE_NAME.fullmatch(name)
                    or not isinstance(data, bytes)
                    or hashlib.sha256(data).hexdigest() != declared.get("sha256")
                    or len(data) != declared.get("size")
                ):
                    db.get(BuildJob, job["id"]).state = "FAILED"
                    db.get(BuildJob, job["id"]).result_json = {"error": "ARTIFACT_MISMATCH"}
                    raise DomainError("ARTIFACT_MISMATCH", 409, "构建制品摘要不一致")
                artifact = self.store.put(
                    db,
                    job["project_id"],
                    data,
                    job["kind"],
                    visibility="private",
                    release_id=job["release_id"],
                    stage="unsigned",
                    candidate_sha=job["candidate_sha"],
                )
                stored.append(
                    {
                        "artifact_id": artifact.id,
                        "logical_name": name,
                        "sha256": artifact.sha256,
                        "size": artifact.size,
                    }
                )
            row = db.get(BuildJob, job["id"])
            row.state, row.updated_at = "VERIFIED", int(time.time())
            row.result_json = {
                "artifacts": stored,
                "report_digest": result.get("report_digest"),
                "runner_attestation": result.get("runner_attestation"),
            }
        return {"job_id": job["id"], "state": "VERIFIED", "artifacts": stored}
