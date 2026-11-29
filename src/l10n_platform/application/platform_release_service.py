import base64
import time

from l10n_platform.adapters.github.trusted_hosted_workflow import BUILD_ARCHES
from l10n_platform.adapters.updates.android_apk import build_android_feed
from l10n_platform.adapters.updates.electron_feed import build_latest_yml
from l10n_platform.adapters.updates.linux_feed import build_linux_feed
from l10n_platform.domain.errors import DomainError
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
        if (release.release_lock or {}).get("delivery_intent") == "windows_website":
            raise DomainError("PRECONDITION_FAILED", 409, "此发行仅供网页下载")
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
        if platform == "web":
            feed, feed_name = None, None
        elif platform == "windows":
            url = self.releases.artifact_url(artifact, download_suffix(platform, artifact.kind))
            feed = build_latest_yml(
                version=release.version,
                url=url,
                sha512=base64.b64encode(sha512).decode(),
                size=size,
                filename=f"installer-{artifact.sha256[:12]}.exe",
                release_date=now,
            )
            feed_name = "latest.yml"
        elif platform == "linux":
            url = self.releases.artifact_url(artifact, download_suffix(platform, artifact.kind))
            feed = build_linux_feed(
                version=release.version,
                url=url,
                sha256=sha256,
                size=size,
                channel=channel,
                release_date=now,
            )
            feed_name = "linux.json"
        elif platform == "android":
            version_code = versioning.next_counter(db, project_id, "android.version_code")
            url = self.releases.artifact_url(artifact, download_suffix(platform, artifact.kind))
            feed = build_android_feed(
                version_name=release.version,
                version_code=version_code,
                url=url,
                sha256=sha256,
                size=size,
                channel=channel,
                release_date=now,
            )
            feed_name = "android.json"
        else:
            raise DomainError("CAPABILITY_MISSING", 409, "此平台不使用原生更新 feed")
        feed_artifact = None
        if feed is not None:
            feed_artifact = self.store.put(
                db,
                project_id,
                feed.encode(),
                "update_feed",
                visibility="public",
                release_id=release.id,
            )
        manifest = self.releases.publish_channel(
            db,
            project_id,
            platform,
            arch,
            channel,
            release.version,
            [artifact] if feed_artifact is None else [artifact, feed_artifact],
            compatibility,
            expected_sequence,
        )
        return {
            "platform": platform,
            "feed_name": feed_name,
            "feed": feed,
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
        arch = BUILD_ARCHES.get(platform)
        if arch is None or platform == "windows":
            raise DomainError("CAPABILITY_MISSING", 409, "此平台不支持签名渠道发布")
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
