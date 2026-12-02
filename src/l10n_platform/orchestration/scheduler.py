import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from sqlalchemy import delete, func, select
from sqlalchemy.orm import aliased

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.application.config_service import effective_config
from l10n_platform.application.onboarding import pending_initial_release
from l10n_platform.domain.config import ScheduleConfig
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    Project,
    ProjectSchedule,
    Run,
    UpstreamPlatformRun,
    UpstreamRelease,
)
from l10n_platform.storage.transactions import write_transaction

BLOCKING = {"CAPABILITY_MISSING", "CONFIG_BLOCKED", "CONFIG_INVALID", "CREDENTIAL_REVOKED"}


class MissingDiscoverer:
    def discover(self, project_id):
        raise DomainError("CAPABILITY_MISSING", 409, "上游发现适配器尚未配置")


class Scheduler:
    """Claims due projects under a short write transaction, then discovers outside it."""

    def __init__(self, sessions, settings, discoverer=None, *, runs=None):
        self.sessions, self.settings = sessions, settings
        self.discoverer = discoverer or MissingDiscoverer()
        self.runs = runs

    def tick(self, now=None):
        use_wall_clock = now is None
        now = int(time.time() if use_wall_clock else now)
        claimed = self.claim(
            self.settings.discovery_concurrency, now, use_wall_clock=use_wall_clock
        )
        if claimed:
            with ThreadPoolExecutor(max_workers=len(claimed)) as pool:
                futures = [pool.submit(self.execute, *claim) for claim in claimed]
                for future in futures:
                    future.result()
        return len(claimed)

    def claim(self, maximum, now=None, *, use_wall_clock=True):
        now = int(time.time()) if now is None else now
        claimed = []
        defaults = ScheduleConfig().model_dump()
        with write_transaction(self.sessions) as db:
            projects = db.scalars(
                select(Project)
                .outerjoin(ProjectSchedule)
                .where(
                    Project.enabled.is_(True),
                    (
                        ProjectSchedule.project_id.is_(None)
                        | (ProjectSchedule.next_discovery_at <= now)
                    ),
                )
                .order_by(ProjectSchedule.next_discovery_at, Project.id)
            )
            for project in projects:
                content = effective_config(db, project.id)["schedule"]["content"] or {}
                config = {**defaults, **content}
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
                if len(claimed) >= maximum:
                    break
        return [(pid, token, now, use_wall_clock) for pid, token in claimed]

    def execute(self, project_id, token, now, use_wall_clock):
        try:
            with self.sessions() as db:
                project = db.get(Project, project_id)
                initial_pending = (
                    project is not None and pending_initial_release(db, project) is not None
                )
            result = (
                {"state": "NO_CHANGE"}
                if initial_pending
                else self.discoverer.discover(project_id) or {}
            )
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
                return  # A later claim owns the schedule; drop this late result.
            completed_at = int(time.time()) if use_wall_clock else now
            if state == "FOUND" and result.get("release") is not None:
                release = result["release"]
                known = db.get(UpstreamRelease, (project_id, release["github_release_id"]))
                if known is not None:
                    if any(getattr(known, key) != value for key, value in release.items()):
                        state, reason = "CONFIG_BLOCKED", "SOURCE_CONFLICT"
                    else:
                        state = "NO_CHANGE"
                else:
                    prior_shas = set(
                        db.scalars(
                            select(UpstreamRelease.commit_sha).where(
                                UpstreamRelease.project_id == project_id,
                                UpstreamRelease.repository == release["repository"],
                                UpstreamRelease.tag == release["tag"],
                            )
                        )
                    )
                    if prior_shas - {release["commit_sha"]}:
                        state, reason = "CONFIG_BLOCKED", "SOURCE_CONFLICT"
                    else:
                        db.add(
                            UpstreamRelease(
                                project_id=project_id, discovered_at=completed_at, **release
                            )
                        )
                        if prior_shas:
                            state = "NO_CHANGE"  # Same tag/commit recreated with a new GitHub ID.
            if state in {"FOUND", "NO_CHANGE"} and self.runs is not None:
                try:
                    with db.begin_nested():
                        busy = self._queue_localization(db, project_id)
                    if busy:
                        state, reason = "WAITING", "OPERATION_RUNNING"
                except DomainError as error:
                    state = "WAITING" if error.code == "OPERATION_RUNNING" else "CONFIG_BLOCKED"
                    reason = error.code
            row.state, row.last_discovery_at, row.reason = state, completed_at, reason
            if row.wake_pending:
                row.next_discovery_at = (
                    completed_at + self.settings.discovery_webhook_cooldown_seconds
                )
                row.wake_pending = False

    def _queue_localization(self, db, project_id):
        project = db.get(Project, project_id)
        if project is None or not project.enabled:
            return
        policy = effective_config(db, project_id)["schedule"]["content"] or {}
        if not policy.get("enabled"):
            return
        pool_id = policy.get("localization_pool_id")
        if not pool_id:
            return  # Discovery-only schedule; no translation pool has been selected.
        upstream = repository_name(project.upstream_url)
        if upstream is None:
            return
        enabled_platforms = list(dict.fromkeys(project.platforms))
        if not enabled_platforms:
            return
        # Retry pre-platform runs that failed extraction after the dispatch migration.
        legacy_catalog_failures = select(Run.id).where(
            Run.project_id == project_id,
            Run.state == "FAILED",
            Run.error_code == "SOURCE_CATALOG_UNAVAILABLE",
            Run.spec["scheduled_platform"].as_string().is_(None),
            func.coalesce(Run.spec["shared_localization"].as_boolean(), False).is_(False),
        )
        db.execute(
            delete(UpstreamPlatformRun).where(
                UpstreamPlatformRun.project_id == project_id,
                UpstreamPlatformRun.run_id.in_(legacy_catalog_failures),
            )
        )
        pinned = (
            self.settings.nightly_tag if self.settings.nightly_project_id == project_id else None
        )
        initial = pending_initial_release(db, project)
        # The nightly tag namespace also identifies rows registered before this filter.
        channel = (
            UpstreamRelease.tag == pinned
            if pinned is not None
            else ~UpstreamRelease.tag.contains("-nightly.")
        )
        linked = aliased(UpstreamRelease)

        def dispatches(release):
            # Release IDs can change when GitHub recreates a release at the same tag/commit.
            return (
                select(UpstreamPlatformRun)
                .join(
                    linked,
                    (linked.project_id == UpstreamPlatformRun.project_id)
                    & (linked.github_release_id == UpstreamPlatformRun.github_release_id),
                )
                .where(
                    linked.project_id == release.project_id,
                    linked.repository == release.repository,
                    linked.tag == release.tag,
                    linked.commit_sha == release.commit_sha,
                    UpstreamPlatformRun.platform.in_(enabled_platforms),
                )
            )

        if initial is not None:
            if initial.repository != upstream:
                return False
            selected = initial
        else:
            dispatched_count = (
                dispatches(UpstreamRelease)
                .with_only_columns(func.count(UpstreamPlatformRun.platform.distinct()))
                .scalar_subquery()
            )
            selected = db.scalar(
                select(UpstreamRelease)
                .where(
                    UpstreamRelease.project_id == project_id,
                    UpstreamRelease.repository == upstream,
                    channel,
                    dispatched_count < len(enabled_platforms),
                )
                .order_by(UpstreamRelease.discovered_at, UpstreamRelease.github_release_id)
                .limit(1)
            )
            if selected is None:
                return False

        rows = db.scalars(dispatches(selected).order_by(UpstreamPlatformRun.github_release_id))
        dispatched = {}
        exact_platforms = set()
        for row in rows:
            dispatched.setdefault(row.platform, row.run_id)
            if row.github_release_id == selected.github_release_id:
                exact_platforms.add(row.platform)

        if initial is not None:
            # Onboarding gates discovery on records under the exact probe release ID.
            for platform in dispatched.keys() - exact_platforms:
                db.add(
                    UpstreamPlatformRun(
                        project_id=project_id,
                        github_release_id=selected.github_release_id,
                        platform=platform,
                        run_id=dispatched[platform],
                    )
                )
        remaining_platforms = [
            platform for platform in enabled_platforms if platform not in dispatched
        ]
        if not remaining_platforms:
            return False
        try:
            run = self.runs.enqueue(
                db,
                SimpleNamespace(id="scheduler"),
                project_id,
                pool_id,
                upstream_release=selected,
                platforms=remaining_platforms,
                shared_localization=True,
            )
        except DomainError as error:
            if error.code != "OPERATION_RUNNING":
                raise
            return True
        db.add_all(
            UpstreamPlatformRun(
                project_id=project_id,
                github_release_id=selected.github_release_id,
                platform=platform,
                run_id=run.id,
            )
            for platform in remaining_platforms
        )
        if selected.localization_run_id is None:
            selected.localization_run_id = run.id  # Legacy first-run pointer.
        return False
