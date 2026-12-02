import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from l10n_platform.adapters.kaggle import KaggleRunner
from l10n_platform.adapters.storage.r2 import R2Client
from l10n_platform.application.build_service import BuildService
from l10n_platform.application.candidate_delivery import GithubCandidateDelivery
from l10n_platform.application.cloud_release_service import CloudReleaseService
from l10n_platform.application.deploy_service import DeployService
from l10n_platform.application.github_service import GithubService
from l10n_platform.application.hosted_collection import HostedCollection
from l10n_platform.application.platform_release_service import PlatformReleaseService
from l10n_platform.application.preview_build import PreviewBuild
from l10n_platform.application.run_service import LeaseLost, RunService
from l10n_platform.application.scheduled_windows import ScheduledWindows
from l10n_platform.application.translation_service import TranslationService
from l10n_platform.application.upstream_release_source import UpstreamReleaseSource
from l10n_platform.application.windows_collection import WindowsCollection
from l10n_platform.artifacts.maintenance import prune
from l10n_platform.artifacts.store import ArtifactStore
from l10n_platform.release.service import ReleaseService
from l10n_platform.security.secrets import SecretVault
from l10n_platform.settings import Settings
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
        store = ArtifactStore(
            settings.artifact_root, settings.artifact_min_free_bytes, settings=settings
        )
        deploy_service = DeployService(sessions, settings, store)
        deploy_service.recover_interrupted()
        builds = BuildService(sessions, store, settings)
        releases = ReleaseService(sessions, settings, store)
        platform_releases = PlatformReleaseService(sessions, settings, store, releases)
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
            artifact_store=store,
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
                for platform in ("web", "linux", "android")
            },
            deploy_service=deploy_service,
            platform_releases=platform_releases,
            preview_build=PreviewBuild(
                sessions,
                settings,
                store,
                KaggleRunner(
                    settings.kaggle_executable,
                    settings.kaggle_token_file,
                    settings.kaggle_owner,
                    settings=settings,
                    download_proxy=(
                        settings.kaggle_download_proxy.get_secret_value()
                        if settings.kaggle_download_proxy
                        else None
                    ),
                ),
            ),
            translation_service=TranslationService(sessions, vault, settings),
        )
        cloud_releases = CloudReleaseService(
            sessions, settings, store, github, r2=R2Client(settings)
        )

        def maintenance():
            cloud_releases.tick()
            prune(
                store,
                sessions,
                retention_count=settings.release_retention_count,
                apply=True,
            )

        if once:
            processed = service.tick()
            maintenance()
            print(f"Processed {processed} localization runs")
            return processed
        run_workers(
            service,
            settings.runner_concurrency,
            stop,
            maintenance=maintenance,
            settings=settings,
        )
    finally:
        engine.dispose()


def run_workers(service, concurrency, stop, *, logger=logger, maintenance=None, settings=None):
    settings = settings if settings is not None else Settings()
    last_maintenance = 0.0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        pending = set()
        while not stop.is_set():
            if (
                maintenance is not None
                and time.monotonic() - last_maintenance
                >= settings.runner_maintenance_interval_seconds
            ):
                try:
                    maintenance()
                except Exception as error:
                    logger.error("Maintenance failed class=%s", type(error).__name__)
                last_maintenance = time.monotonic()
            capacity = concurrency - len(pending)
            if capacity:
                try:
                    pending.update(
                        pool.submit(service.execute, *claim) for claim in service.claim(capacity)
                    )
                except Exception as error:
                    logger.error("Worker claim failed class=%s", type(error).__name__)
            if not pending:
                stop.wait(settings.worker_poll_interval_seconds)
                continue
            done, pending = wait(
                pending, timeout=settings.worker_poll_interval_seconds, return_when=FIRST_COMPLETED
            )
            for future in done:
                try:
                    future.result()
                except LeaseLost:
                    continue
                except Exception as error:
                    logger.error("Worker execution failed class=%s", type(error).__name__)
