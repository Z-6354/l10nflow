import time
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from l10n_platform.adapters.deploy.web_atomic import WebAtomicDeployer
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.release.retention import effective_count
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import Artifact, Deployment
from l10n_platform.storage.transactions import write_transaction


class DeployService:
    def __init__(self, sessions, settings, store):
        self.sessions, self.settings, self.store = sessions, settings, store
        self.deployer = WebAtomicDeployer(settings.deploy_root, settings=settings)

    def _receipt(self, project_id, release_id, artifact, entry):
        return {
            "project_id": project_id,
            "release_id": release_id,
            "artifact_id": artifact.id,
            "artifact_sha256": artifact.sha256,
            "target": str(self.settings.deploy_root / project_id),
            "previous": None,
            "current": None,
            "entry": entry,
            "status": "DEPLOYING",
            "at": int(time.time()),
        }

    def _pending(self, db, project_id, release_id, artifact, entry, operation_id):
        """Persist the artifact reference before any external filesystem action.

        Retention treats a pending deployment as a live reference, so the row must
        commit before the deployer can switch ``current`` or a concurrent
        publish could delete the artifact mid-deploy.
        """
        receipt = self._receipt(project_id, release_id, artifact, entry)
        if operation_id is not None:
            receipt["operation_id"] = operation_id
        row = Deployment(
            project_id=project_id,
            release_id=release_id,
            artifact_id=artifact.id,
            target_ref=receipt["target"],
            previous_ref=None,
            current_ref=None,
            state="DEPLOYING",
            receipt=receipt,
            receipt_digest=digest(receipt),
            created_at=receipt["at"],
        )
        db.add(row)
        db.flush()
        return row.id

    def _finish(self, db, row, state, result, entry):
        if row is None:
            raise DomainError("NOT_FOUND", 404, "部署回执不存在")
        receipt = dict(row.receipt or {})
        receipt.pop("target_version_ref", None)
        receipt.update(
            {
                "previous": result.get("previous"),
                "current": result.get("current"),
                "entry": entry,
                "status": state,
                "at": int(time.time()),
                "finished_at_ns": time.time_ns(),
            }
        )
        row.state = state
        row.previous_ref = receipt["previous"]
        row.current_ref = receipt["current"]
        row.receipt = receipt
        row.receipt_digest = digest(receipt)
        db.flush()
        operation_id = receipt.get("operation_id")
        if operation_id is not None and state != "DEPLOYING":
            audit(
                db,
                "runner",
                "WEB_DEPLOYED" if state == "DEPLOYED" else "WEB_DEPLOY_FAILED",
                row.id,
                row.project_id,
                {"run_id": operation_id, "state": state, "current": row.current_ref},
            )
        return row

    @staticmethod
    def _interrupted(*, manual_only=False):
        query = select(Deployment).where(
            Deployment.state == "DEPLOYING",
            Deployment.receipt["target_version_ref"].as_string().is_not(None),
        )
        if manual_only:
            query = query.where(Deployment.receipt["operation_id"].as_string().is_(None))
        return query

    def _recover_project(self, db, project_id, *, retry_id=None, manual_only=False):
        """Run under the project lock, so only an abandoned switch can be pending."""
        rows = db.scalars(
            self._interrupted(manual_only=manual_only).where(
                Deployment.project_id == project_id,
                Deployment.target_ref == str(self.settings.deploy_root / project_id),
            )
        )
        for row in rows:
            current = self.deployer.current_ref(project_id)
            previous = row.previous_ref
            if current == row.receipt["target_version_ref"] and current != previous:
                self.deployer.switch_ref(project_id, previous)
                current = previous
            self._finish(
                db,
                row,
                "DEPLOYING" if row.id == retry_id else "DEPLOY_FAILED",
                {"previous": previous, "current": current},
                row.receipt["entry"],
            )

    def recover_interrupted(self, *, manual_only=False):
        with self.sessions() as db:
            projects = {
                row.project_id
                for row in db.scalars(self._interrupted(manual_only=manual_only))
                if row.target_ref == str(self.settings.deploy_root / row.project_id)
            }
        for project_id in sorted(projects):
            with self.deployer.lock(project_id), write_transaction(self.sessions) as db:
                self._recover_project(db, project_id, manual_only=manual_only)

    def deploy(
        self,
        project_id,
        release_version,
        artifact_id,
        entry="index.html",
        *,
        authorize=None,
        operation_id=None,
    ):
        with write_transaction(self.sessions) as db:
            if authorize is not None:
                authorize(db)
            release = versioning.require(db, project_id, release_version, "web")
            if release.state != "PUBLISHED":
                raise DomainError("PRECONDITION_FAILED", 409, "发行版本尚未发布")
            artifact = db.get(Artifact, artifact_id)
            if (
                artifact is None
                or artifact.project_id != project_id
                or artifact.release_id != release.id
                or artifact.kind != "web_bundle"
                or artifact.stage != "final"
            ):
                raise DomainError("ARTIFACT_MISMATCH", 409, "部署制品不属于本次发行")
            release_id = release.id
            existing = None
            if operation_id is not None:
                existing = db.scalar(
                    select(Deployment).where(
                        Deployment.project_id == project_id,
                        Deployment.receipt["operation_id"].as_string() == operation_id,
                    )
                )
                if existing is not None and (
                    existing.release_id != release_id
                    or existing.artifact_id != artifact_id
                    or existing.receipt.get("entry") != entry
                    or existing.target_ref != str(self.settings.deploy_root / project_id)
                ):
                    raise DomainError("SOURCE_CONFLICT", 409, "部署任务与保存的回执不一致")
                if existing is not None and existing.state == "DEPLOYED":
                    return existing
            pending_id = (
                existing.id
                if existing is not None
                else self._pending(db, project_id, release_id, artifact, entry, operation_id)
            )
            attempt = None
            if operation_id is not None:
                attempt = uuid4().hex
                pending = db.get(Deployment, pending_id)
                pending.state = "DEPLOYING"
                pending.receipt = {**pending.receipt, "status": "DEPLOYING", "attempt": attempt}
                pending.receipt_digest = digest(pending.receipt)
            snapshot = SimpleNamespace(
                id=artifact.id,
                sha256=artifact.sha256,
                size=artifact.size,
                kind=artifact.kind,
            )

        def owned_attempt(db):
            if authorize is not None:
                authorize(db)
            row = db.get(Deployment, pending_id)
            if row is None or row.state != "DEPLOYING" or row.receipt.get("attempt") != attempt:
                raise DomainError("SOURCE_CONFLICT", 409, "部署尝试已失去所有权")
            return row

        preparation_error = None
        try:
            with self.store.open_verified(snapshot) as handle:
                target_ref = self.deployer.prepare(project_id, snapshot, handle, entry)
        except DomainError as error:
            preparation_error = error
        except Exception:
            preparation_error = DomainError("DEPLOY_FAILED", 503, "部署执行失败")

        # Keep the project lock from recovery through final receipt. Another
        # process can only see a journal as abandoned after this lock is released.
        with self.deployer.lock(project_id):
            with write_transaction(self.sessions) as db:
                row = owned_attempt(db)
                self._recover_project(db, project_id, retry_id=row.id)
                previous = self.deployer.current_ref(project_id)
                result = {"previous": previous, "current": previous}
                if preparation_error is not None:
                    self._finish(db, row, "DEPLOY_FAILED", result, entry)
                else:
                    row.previous_ref = previous
                    row.current_ref = previous
                    row.receipt = {**row.receipt, **result, "target_version_ref": target_ref}
                    row.receipt_digest = digest(row.receipt)
            if preparation_error is not None:
                raise preparation_error

            # The journal above is already committed. Recheck authority under
            # the writer lock at the filesystem switch and final receipt.
            try:
                with write_transaction(self.sessions) as db:
                    owned_attempt(db)
                    if previous != target_ref:
                        self.deployer.switch_ref(project_id, target_ref)
                healthy = self.deployer.healthy(project_id, snapshot, entry)
                with write_transaction(self.sessions) as db:
                    row = owned_attempt(db)
                    if not healthy and previous != target_ref:
                        self.deployer.switch_ref(project_id, previous)
                    result["current"] = target_ref if healthy else previous
                    row = self._finish(
                        db, row, "DEPLOYED" if healthy else "DEPLOY_FAILED", result, entry
                    )
            except OSError:
                # Recovery still has the journal if the actual switch state is unknown.
                raise DomainError("DEPLOY_FAILED", 503, "部署指针更新失败") from None

            if not healthy:
                error = DomainError("DEPLOY_FAILED", 503, "部署入口健康检查失败，已回退")
                error.deploy_state = result
                raise error
            # A pending deployment may have prepared its target outside this lock.
            with write_transaction(self.sessions) as db:
                keep = effective_count(db, project_id, self.settings.release_retention_count)
                pending = set(
                    db.scalars(
                        select(Artifact.sha256)
                        .join(
                            Deployment,
                            Deployment.artifact_id == Artifact.id,
                        )
                        .where(Deployment.project_id == project_id, Deployment.state == "DEPLOYING")
                    )
                )
                self.deployer.prune_versions(project_id, keep, pending)
            return row
