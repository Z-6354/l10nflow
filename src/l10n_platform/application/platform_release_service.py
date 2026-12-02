import base64
import time

from l10n_platform.adapters.updates.android_apk import build_android_feed
from l10n_platform.adapters.updates.electron_feed import build_latest_yml
from l10n_platform.adapters.updates.linux_feed import build_linux_feed
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import RELEASE
from l10n_platform.release import versioning
from l10n_platform.release.service import download_suffix
from l10n_platform.storage.models import Artifact, ChannelHead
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
        with write_transaction(self.sessions) as db:
            return self.publish_in_transaction(
                db,
                project_id,
                release_version,
                platform,
                arch,
                channel,
                artifact_id,
                compatibility,
                expected_sequence,
            )

    def publish_in_transaction(
        self,
        db,
        project_id,
        release_version,
        platform,
        arch,
        channel,
        artifact_id,
        compatibility,
        expected_sequence,
    ):
        release = versioning.require(db, project_id, release_version, platform)
        if release.state != "PUBLISHED":
            raise DomainError("PRECONDITION_FAILED", 409, "发行版本尚未发布")
        artifact = db.get(Artifact, artifact_id)
        allowed = {"installer", "web_bundle"} if platform == "web" else {"installer"}
        if (
            artifact is None
            or artifact.project_id != project_id
            or artifact.release_id != release.id
            or artifact.stage != "final"
            or artifact.kind not in allowed
            or artifact.visibility != "public"
        ):
            raise DomainError("ARTIFACT_MISMATCH", 409, "平台发布需要公开的 final installer 制品")
        size, sha256, sha512 = self.store.digests(artifact)
        now = int(time.time())
        version_code = None
        feeds = {}
        if platform != "web":
            suffix = download_suffix(platform, artifact.kind)
            url = self.releases.artifact_url(artifact, suffix)
        if platform == "linux":
            feeds["linux.json"] = build_linux_feed(
                version=release.version,
                url=url,
                sha256=sha256,
                size=size,
                channel=channel,
                release_date=now,
            )
        if platform in {"windows", "linux"}:
            name = "latest.yml" if platform == "windows" else "latest-linux.yml"
            feeds[name] = build_latest_yml(
                version=release.version,
                url=url,
                sha512=base64.b64encode(sha512).decode(),
                size=size,
                filename=self.releases.artifact_filename(artifact, suffix),
                release_date=now,
            )
        elif platform == "android":
            version_code = versioning.next_counter(db, project_id, "android.version_code")
            feeds["android.json"] = build_android_feed(
                version_name=release.version,
                version_code=version_code,
                url=url,
                sha256=sha256,
                size=size,
                channel=channel,
                release_date=now,
            )
        elif platform != "web":
            raise DomainError("CAPABILITY_MISSING", 409, "此平台不使用原生更新 feed")
        feed_artifacts = {
            name: self.store.put(
                db,
                project_id,
                feed.encode(),
                "update_feed",
                visibility="public",
                release_id=release.id,
            )
            for name, feed in feeds.items()
        }
        manifest = self.releases.publish_channel(
            db,
            project_id,
            platform,
            arch,
            channel,
            release.version,
            [artifact, *feed_artifacts.values()],
            compatibility,
            expected_sequence,
            feed_names={item.id: name for name, item in feed_artifacts.items()}
            if platform in {"windows", "linux"}
            else None,
        )
        feed_name = next(iter(feeds), None)
        feed_artifact = feed_artifacts.get(feed_name)
        return {
            "platform": platform,
            "feed_name": feed_name,
            "feed": feeds.get(feed_name),
            "feed_artifact_id": feed_artifact.id if feed_artifact else None,
            "version_code": version_code,
            "manifest": manifest,
        }

    def publish_website_channel(
        self,
        db,
        project_id,
        release_version,
        platform,
        artifact_id,
        *,
        channel="stable",
    ):
        """Idempotently publish a signed channel manifest for a hosted website release."""
        platform_rules = RELEASE.platforms.get(platform)
        if platform_rules is None:
            raise DomainError("CAPABILITY_MISSING", 409, "此平台不支持签名渠道发布")
        arch = platform_rules.channel_arch
        head = db.get(ChannelHead, (project_id, platform, arch, channel))
        if head is not None and isinstance(head.manifest_json, dict):
            signed = head.manifest_json.get("signed") or {}
            head_release = signed.get("release") or {}
            artifacts = signed.get("artifacts") or []
            if head_release.get("version") == release_version and any(
                isinstance(item, dict) and item.get("id") == artifact_id for item in artifacts
            ):
                return {
                    "platform": platform,
                    "arch": arch,
                    "channel": channel,
                    "manifest": head.manifest_json,
                }
        outcome = self.publish_in_transaction(
            db,
            project_id,
            release_version,
            platform,
            arch,
            channel,
            artifact_id,
            {},
            head.sequence if head else 0,
        )
        return {**outcome, "arch": arch, "channel": channel}
