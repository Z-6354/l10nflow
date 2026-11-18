"""Durable localization runs: extract, translate and write back, resumable per step."""

import threading
import time
from contextlib import contextmanager

from sqlalchemy import select

from l10n_platform.application import source_workspace
from l10n_platform.application.translation_service import TranslationService
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import (
    Operation,
    Project,
    RepositoryBinding,
    RepositoryJob,
    Run,
    RunStep,
    TranslationJob,
)
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation import selector
from l10n_platform.translation.extractor import MissingExtractor

STEPS = ("EXTRACT", "TRANSLATE", "WRITE")
ACTIVE = {"PENDING", "RUNNING", "WAITING_RESOURCE", "WAITING_NETWORK", "CONFIG_BLOCKED"}
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}
BLOCKING = {"CAPABILITY_MISSING", "CONFIG_BLOCKED", "CONFIG_INVALID", "CREDENTIAL_REVOKED"}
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
    ):
        self.sessions, self.settings = sessions, settings
        self.extractor = extractor or MissingExtractor()
        self.translation_service = translation_service or TranslationService(
            sessions, vault, settings
        )

    # -- enqueue / claim -------------------------------------------------

    def enqueue(self, db, actor, project_id, pool_id, locale="zh-CN"):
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
        head = self._locked_head(db, project_id, binding)
        if head is None:
            raise DomainError("CAPABILITY_MISSING", 409, "来源锁缺少已核验的默认分支提交")
        pool, _ = selector.pool_revision(db, pool_id)
        if pool.project_id not in (None, project_id):
            raise DomainError("CONFIG_INVALID", 422, "资源池不属于此项目")
        active = db.scalar(
            select(Run)
            .where(Run.project_id == project_id, Run.state.in_(ACTIVE))
            .order_by(Run.created_at.desc())
        )
        if active is not None:
            raise DomainError("OPERATION_RUNNING", 409, "此项目已有本地化运行正在进行")
        now = int(time.time())
        run = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="PENDING",
            phase="QUEUED",
            spec={
                "pool_id": pool_id,
                "locale": locale,
                "platforms": list(project.platforms),
                "steps": list(STEPS),
                "source_head": head,
                "source_digest": binding.source_digest or digest({"head": head}),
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
        for position, name in enumerate(STEPS, start=1):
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
            runs = list(
                db.scalars(
                    select(Run)
                    .where(
                        Run.state.in_(ACTIVE),
                        Run.next_retry_at <= now,
                        Run.lease_expires_at <= now,
                    )
                    .order_by(Run.created_at)
                    .limit(maximum)
                )
            )
            for run in runs:
                run.state, run.phase = "RUNNING", "CLAIMED"
                run.lease_token += 1
                run.lease_expires_at = now + self.settings.run_lease_seconds
                run.attempts += 1
                run.updated_at = now
                claimed.append((run.id, run.lease_token))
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
            except Exception:
                self._fail(run_id, token, "INTERNAL_ERROR", False, None)

    def _extract(self, run_id, spec, token):
        head = spec.get("source_head")
        if not isinstance(head, str) or not source_workspace.SHA.fullmatch(head):
            raise DomainError("SOURCE_INVALID", 409, "运行缺少锁定的来源提交")
        with self.sessions() as db:
            project = db.get(Project, self._project_of(db, run_id))
            platforms = list(spec.get("platforms") or project.platforms)
            source_digest = spec.get("source_digest") or digest({"head": head})
        mirror = source_workspace.find_mirror(self.settings.workspace_root, project.id, head)
        sources = self.settings.workspace_root / project.id / "sources"
        root = source_workspace.materialize(
            mirror,
            head,
            sources,
            timeout=self.settings.git_timeout_seconds,
            paths=self.settings.extractor_source_path_list(),
        )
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
            self._fence(db, run_id, token)
            step = db.get(RunStep, step_id)
            if step is None:
                raise LeaseLost
            step.state, step.result = "SUCCEEDED", result
            step.finished_at, step.updated_at = now, now

    def _complete_run(self, run_id, token):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            run = self._fence(db, run_id, token)
            run.state, run.phase, run.error_code = "SUCCEEDED", "DONE", None
            run.result = {"steps": list(STEPS)}
            run.lease_expires_at, run.next_retry_at = 0, 0
            run.updated_at = now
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

    def _fail(self, run_id, token, code, retryable, retry_after):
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
            audit(
                db,
                "runner",
                "LOCALIZATION_RUN_FAILED",
                run_id,
                run.project_id,
                {"code": code, "state": state},
            )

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
            audit(db, actor, "LOCALIZATION_RUN_CANCELLED", run_id, run.project_id, {})
            return run
