import time

from sqlalchemy import select

from l10n_platform.application.config_service import effective_config
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project, ProjectSchedule
from l10n_platform.storage.transactions import write_transaction

DEFAULTS = {"enabled": False, "discover_interval_seconds": 900}
WEBHOOK_INTERVAL_SECONDS = 60
BLOCKING = {"CAPABILITY_MISSING", "CONFIG_BLOCKED", "CONFIG_INVALID", "CREDENTIAL_REVOKED"}


class MissingDiscoverer:
    def discover(self, project_id):
        raise DomainError("CAPABILITY_MISSING", 409, "上游发现适配器尚未配置")


class Scheduler:
    """Claims due projects under a short write transaction, then discovers outside it."""

    def __init__(self, sessions, settings, discoverer=None):
        self.sessions, self.settings = sessions, settings
        self.discoverer = discoverer or MissingDiscoverer()

    def tick(self, now=None):
        use_wall_clock = now is None
        now = int(time.time() if use_wall_clock else now)
        claimed = []
        with write_transaction(self.sessions) as db:
            for project in db.scalars(select(Project).where(Project.enabled.is_(True))):
                content = effective_config(db, project.id)["schedule"]["content"] or {}
                config = {**DEFAULTS, **content}
                if not config["enabled"]:
                    continue
                row = db.get(ProjectSchedule, project.id)
                if row is None:
                    row = ProjectSchedule(
                        project_id=project.id,
                        last_discovery_at=0,
                        next_discovery_at=0,
                        state="IDLE",
                        reason=None,
                    )
                    db.add(row)
                    db.flush()
                # A crashed RUNNING claim becomes reclaimable once its interval elapses.
                if row.next_discovery_at > now:
                    continue
                row.state = "RUNNING"
                row.wake_pending = False
                row.lease_token = (row.lease_token or 0) + 1
                row.next_discovery_at = now + config["discover_interval_seconds"]
                claimed.append((project.id, row.lease_token))
        for project_id, token in claimed:
            try:
                result = self.discoverer.discover(project_id) or {}
                state = result.get("state", "NO_CHANGE")
                if state not in ("NO_CHANGE", "FOUND"):
                    state = "FAILED"
                reason = None
            except DomainError as error:
                state = "CONFIG_BLOCKED" if error.code in BLOCKING else "WAITING"
                reason = error.code
            except Exception:
                state, reason = "FAILED", "INTERNAL_ERROR"
            with write_transaction(self.sessions) as db:
                row = db.get(ProjectSchedule, project_id)
                if row is None or row.lease_token != token:
                    continue  # A later claim owns the schedule; drop this late result.
                completed_at = int(time.time()) if use_wall_clock else now
                row.state, row.last_discovery_at, row.reason = state, completed_at, reason
                if row.wake_pending:
                    row.next_discovery_at = completed_at + WEBHOOK_INTERVAL_SECONDS
                    row.wake_pending = False
        return len(claimed)
