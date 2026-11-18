import time

from l10n_platform.adapters.deploy.web_atomic import WebAtomicDeployer
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.storage.models import Artifact, Deployment
from l10n_platform.storage.transactions import write_transaction


class DeployService:
    def __init__(self, sessions, settings, store):
        self.sessions, self.settings, self.store = sessions, settings, store
        self.deployer = WebAtomicDeployer(settings.deploy_root)

    def _record(self, db, project_id, release_id, artifact, state, result, entry):
        receipt = {
            "project_id": project_id,
            "release_id": release_id,
            "artifact_id": artifact.id,
            "artifact_sha256": artifact.sha256,
            "target": str(self.settings.deploy_root / project_id),
            "previous": result.get("previous"),
            "current": result.get("current"),
            "entry": entry,
            "status": state,
            "at": int(time.time()),
        }
        row = Deployment(
            project_id=project_id,
            release_id=release_id,
            artifact_id=artifact.id,
            target_ref=receipt["target"],
            previous_ref=receipt["previous"],
            current_ref=receipt["current"],
            state=state,
            receipt=receipt,
            receipt_digest=digest(receipt),
            created_at=receipt["at"],
        )
        db.add(row)
        db.flush()
        return row

    def deploy(self, project_id, release_version, artifact_id, entry="index.html"):
        with self.sessions() as db:
            release = versioning.require(db, project_id, release_version)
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
        try:
            with self.store.open_verified(artifact) as handle:
                result = self.deployer.deploy(project_id, artifact, handle, entry)
        except DomainError as error:
            state = getattr(error, "deploy_state", None)
            if state is None:
                current = self.deployer.current_ref(project_id)
                state = {"previous": current, "current": current}
            with write_transaction(self.sessions) as failure_db:
                self._record(
                    failure_db, project_id, release_id, artifact, "DEPLOY_FAILED", state, entry
                )
            raise
        except Exception:
            current = self.deployer.current_ref(project_id)
            with write_transaction(self.sessions) as failure_db:
                self._record(
                    failure_db,
                    project_id,
                    release_id,
                    artifact,
                    "DEPLOY_FAILED",
                    {"previous": current, "current": current},
                    entry,
                )
            raise DomainError("DEPLOY_FAILED", 503, "部署执行失败") from None
        with write_transaction(self.sessions) as db:
            return self._record(db, project_id, release_id, artifact, "DEPLOYED", result, entry)
