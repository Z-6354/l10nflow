import hashlib
import re
import time

from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.storage.models import BuildJob, Project
from l10n_platform.storage.transactions import write_transaction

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
    ):
        if db.get(Project, project_id) is None:
            raise DomainError("NOT_FOUND", 404, "项目不存在")
        if platform not in PLATFORMS or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", arch):
            raise DomainError("CONFIG_INVALID", 422, "构建平台或架构无效")
        if not SHA.fullmatch(candidate_sha):
            raise DomainError("SOURCE_INVALID", 409, "候选提交无效")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", toolchain_digest):
            raise DomainError("CONFIG_INVALID", 422, "工具链摘要无效")
        release = versioning.require(db, project_id, release_version)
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
