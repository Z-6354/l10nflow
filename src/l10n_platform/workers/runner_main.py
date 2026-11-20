import logging
import threading

from l10n_platform.adapters.kaggle import KaggleRunner
from l10n_platform.application.build_service import BuildService
from l10n_platform.application.candidate_delivery import GithubCandidateDelivery
from l10n_platform.application.deploy_service import DeployService
from l10n_platform.application.github_service import GithubService
from l10n_platform.application.hosted_collection import HostedCollection
from l10n_platform.application.preview_build import PreviewBuild
from l10n_platform.application.run_service import RunService
from l10n_platform.application.scheduled_windows import ScheduledWindows
from l10n_platform.application.translation_service import TranslationService
from l10n_platform.application.upstream_release_source import UpstreamReleaseSource
from l10n_platform.application.windows_collection import WindowsCollection
from l10n_platform.artifacts.store import ArtifactStore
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
        github = GithubService(sessions, vault, settings)
        release_source = UpstreamReleaseSource(sessions, github, settings)
        delivery = GithubCandidateDelivery(sessions, github, settings)
        store = ArtifactStore(settings.artifact_root, settings.artifact_min_free_bytes)
        builds = BuildService(sessions, store, settings)
        scheduled_windows = ScheduledWindows(
            sessions,
            settings,
            github,
            delivery,
            release_source,
            builds,
            WindowsCollection(builds, settings.workspace_root),
        )
        service = RunService(
            sessions,
            vault,
            settings,
            extractor=extractor,
            release_source=release_source,
            candidate_delivery=delivery,
            scheduled_windows=scheduled_windows,
            hosted_builds={
                platform: ScheduledWindows(
                    sessions,
                    settings,
                    github,
                    delivery,
                    release_source,
                    builds,
                    HostedCollection(builds, settings.workspace_root, platform),
                    platform=platform,
                )
                for platform in ("web", "linux")
            },
            deploy_service=DeployService(sessions, settings, store),
            preview_build=PreviewBuild(
                sessions,
                settings,
                store,
                KaggleRunner(
                    settings.kaggle_executable,
                    settings.kaggle_token_file,
                    settings.kaggle_owner,
                    download_proxy=(
                        settings.kaggle_download_proxy.get_secret_value()
                        if settings.kaggle_download_proxy
                        else None
                    ),
                ),
            ),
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
