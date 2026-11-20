import logging
import threading

from l10n_platform.application.github_service import GithubService
from l10n_platform.application.run_service import RunService
from l10n_platform.orchestration.github_discovery import GithubReleaseDiscoverer
from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.security.secrets import SecretVault
from l10n_platform.storage.db import check_schema, make_engine, session_factory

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
        while not stop.is_set():
            try:
                claimed = service.tick()
                if once:
                    print(f"Processed {claimed} discovery tick(s)")
                    return claimed
            except Exception as exc:
                logger.error("Scheduler iteration failed class=%s", type(exc).__name__)
                if once:
                    raise RuntimeError("Scheduler failed; inspect database health") from None
            stop.wait(3)
    finally:
        engine.dispose()
