import logging
import threading

from l10n_platform.application.github_service import GithubService
from l10n_platform.application.run_service import RunService
from l10n_platform.orchestration.github_discovery import GithubReleaseDiscoverer
from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.security.secrets import SecretVault
from l10n_platform.storage.db import check_schema, make_engine, session_factory
from l10n_platform.workers.runner_main import run_workers

logger = logging.getLogger("l10nflow.scheduler")


def scheduler(settings, *, once=False, stop=None):
    engine = make_engine(settings.database_url)
    stop = stop or threading.Event()
    try:
        check_schema(engine)
        sessions = session_factory(engine)
        vault = SecretVault(settings.master_key_file)
        github = GithubService(sessions, vault, settings)
        service = Scheduler(
            sessions,
            settings,
            discoverer=GithubReleaseDiscoverer(
                sessions,
                github,
                nightly_project_id=settings.nightly_project_id,
                nightly_tag=settings.nightly_tag,
            ),
            runs=RunService(sessions, vault, settings),
        )
        if once:
            claimed = service.tick()
            print(f"Processed {claimed} discovery tick(s)")
            return claimed
        run_workers(service, settings.discovery_concurrency, stop, logger=logger)
    finally:
        engine.dispose()
