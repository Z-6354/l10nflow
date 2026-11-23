import time
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from l10n_platform.adapters.deploy.web_atomic import WebAtomicDeployer
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import Artifact, Deployment
from l10n_platform.storage.transactions import write_transaction


class DeployService:
    def __init__(self, sessions, settings, store):
        self.sessions, self.settings, self.store = sessions, settings, store
        self.deployer = WebAtomicDeployer(settings.deploy_root)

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

        Retention treats any deployment row as a live reference, so the row must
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
        receipt.update(
            {
                "previous": result.get("previous"),
                "current": result.get("current"),
                "entry": entry,
                "status": state,
                "at": int(time.time()),
            }
        )
        row.state = state
        row.previous_ref = receipt["previous"]
        row.current_ref = receipt["current"]
        row.receipt = receipt
        row.receipt_digest = digest(receipt)
        db.flush()
        return row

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

        @contextmanager
        def switch_authority():
            with write_transaction(self.sessions) as db:
                owned_attempt(db)
                yield

        def finish(state, result=None):
            with write_transaction(self.sessions) as db:
                row = owned_attempt(db)
                if result is None:
                    current = self.deployer.current_ref(project_id)
                    result = {"previous": current, "current": current}
                row = self._finish(db, row, state, result, entry)
                if operation_id is not None:
                    audit(
                        db,
                        "runner",
                        "WEB_DEPLOYED" if state == "DEPLOYED" else "WEB_DEPLOY_FAILED",
                        row.id,
                        project_id,
                        {"run_id": operation_id, "state": state, "current": row.current_ref},
                    )
                return row

        try:
            with self.store.open_verified(snapshot) as handle:
                result = self.deployer.deploy(
                    project_id,
                    snapshot,
                    handle,
                    entry,
                    **(
                        {"switch_authority": switch_authority}
                        if authorize is not None or attempt is not None
                        else {}
                    ),
                )
        except DomainError as error:
            finish("DEPLOY_FAILED", getattr(error, "deploy_state", None))
            raise
        except Exception:
            finish("DEPLOY_FAILED")
            raise DomainError("DEPLOY_FAILED", 503, "部署执行失败") from None
        return finish("DEPLOYED", result)
