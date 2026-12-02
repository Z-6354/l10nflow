import logging
import threading

from l10n_platform.application.github_service import GithubService
from l10n_platform.application.project_service import ProjectService
from l10n_platform.security.secrets import SecretVault
from l10n_platform.storage.db import check_schema, make_engine, session_factory

logger = logging.getLogger("l10nflow.controller")


def controller(settings, *, once=False, stop=None):
    engine = make_engine(settings.database_url)
    stop = stop or threading.Event()
    try:
        check_schema(engine)
        sessions = session_factory(engine)
        vault = SecretVault(settings.master_key_file)
        github = GithubService(sessions, vault, settings)
        service = ProjectService(sessions, github, vault, settings)
        while not stop.is_set():
            try:
                completed = service.tick()
                if once:
                    print(f"Processed {completed} repository operations")
                    return completed
            except Exception as exc:
                # No exception payloads: they may contain credentials or remote responses.
                logger.error("Controller iteration failed class=%s", type(exc).__name__)
                if once:
                    raise RuntimeError("Controller failed; inspect database health") from None
            stop.wait(settings.controller_poll_interval_seconds)
    finally:
        engine.dispose()
