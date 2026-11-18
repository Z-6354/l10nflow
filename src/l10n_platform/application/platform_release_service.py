import time

from l10n_platform.adapters.updates.android_apk import build_android_feed
from l10n_platform.adapters.updates.electron_feed import build_latest_yml
from l10n_platform.adapters.updates.linux_feed import build_linux_feed
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.release.service import download_suffix
from l10n_platform.storage.models import Artifact
from l10n_platform.storage.transactions import write_transaction


class PlatformReleaseService:
    def __init__(self, sessions, settings, store, releases):
        self.sessions, self.settings, self.store, self.releases = (
            sessions,
            settings,
            store,
            releases,
        )

    def publish(
        self,
        project_id,
        release_version,
        platform,
        arch,
        channel,
        artifact_id,
        compatibility,
        expected_sequence,
    ):
        with self.sessions() as db:
            release = versioning.require(db, project_id, release_version)
            if release.state != "PUBLISHED":
                raise DomainError("PRECONDITION_FAILED", 409, "发行版本尚未发布")
            artifact = db.get(Artifact, artifact_id)
            if (
                artifact is None
                or artifact.project_id != project_id
                or artifact.release_id != release.id
                or artifact.stage != "final"
                or artifact.kind != "installer"
                or artifact.visibility != "public"
            ):
                raise DomainError(
                    "ARTIFACT_MISMATCH", 409, "平台发布需要公开的 final installer 制品"
                )
            release_version = release.version
            release_id = release.id
        data = self.store.read(artifact)
        now = int(time.time())
        version_code = None
        if platform == "windows":
            url = self.releases.artifact_url(artifact, download_suffix(platform, artifact.kind))
            feed = build_latest_yml(
                version=release_version,
                url=url,
                data=data,
                filename=f"installer-{artifact.sha256[:12]}.exe",
                release_date=now,
            )
            feed_name = "latest.yml"
        elif platform == "linux":
            url = self.releases.artifact_url(artifact, download_suffix(platform, artifact.kind))
            feed = build_linux_feed(
                version=release_version, url=url, data=data, channel=channel, release_date=now
            )
            feed_name = "linux.json"
        elif platform == "android":
            # Reserve the number in its own short transaction; later failures leave a gap.
            with write_transaction(self.sessions) as counter_db:
                version_code = versioning.next_counter(
                    counter_db, project_id, "android.version_code"
                )
            url = self.releases.artifact_url(artifact, download_suffix(platform, artifact.kind))
            feed = build_android_feed(
                version_name=release_version,
                version_code=version_code,
                url=url,
                data=data,
                channel=channel,
                release_date=now,
            )
            feed_name = "android.json"
        else:
            raise DomainError("CAPABILITY_MISSING", 409, "此平台不使用原生更新 feed")
        with write_transaction(self.sessions) as db:
            feed_artifact = self.store.put(
                db,
                project_id,
                feed.encode(),
                "update_feed",
                visibility="public",
                release_id=release_id,
            )
            manifest = self.releases.publish_channel(
                db,
                project_id,
                platform,
                arch,
                channel,
                release_version,
                [artifact, feed_artifact],
                compatibility,
                expected_sequence,
            )
        return {
            "platform": platform,
            "feed_name": feed_name,
            "feed": feed,
            "feed_artifact_id": feed_artifact.id,
            "version_code": version_code,
            "manifest": manifest,
        }
