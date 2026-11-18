import logging
import threading

from l10n_platform.application.run_service import RunService
from l10n_platform.application.translation_service import TranslationService
from l10n_platform.security.secrets import SecretVault
from l10n_platform.storage.db import check_schema, make_engine, session_factory
from l10n_platform.translation.extractor import ExtractorBridge, MissingExtractor

logger = logging.getLogger("l10nflow.runner")


def runner(settings, *, once=False, stop=None):
    engine = make_engine(settings.database_url)
    stop = stop or threading.Event()
    try:
        check_schema(engine)
        sessions = session_factory(engine)
        vault = SecretVault(settings.master_key_file)
        extractor = (
            ExtractorBridge(settings.extractor_bridge, timeout=settings.extractor_timeout_seconds)
            if settings.extractor_bridge
            else MissingExtractor()
        )
        service = RunService(
            sessions,
            vault,
            settings,
            extractor=extractor,
            translation_service=TranslationService(sessions, vault, settings),
        )
        while not stop.is_set():
            try:
                processed = service.tick()
                if once:
                    print(f"Processed {processed} localization runs")
                    return processed
            except Exception as exc:
                # Exception payloads may contain provider responses; log only the class.
                logger.error("Runner iteration failed class=%s", type(exc).__name__)
                if once:
                    raise RuntimeError("Runner failed; inspect database health") from None
            stop.wait(3)
    finally:
        engine.dispose()
