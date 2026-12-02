import base64
import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select

from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.release import CHANNEL_SCHEMA_VERSION, CHANNEL_SIGNATURE_ALGORITHM
from l10n_platform.policies import RELEASE
from l10n_platform.release import retention, versioning
from l10n_platform.storage.models import Artifact, ChannelHead, ChannelManifest, Release

ELECTRON_FEED_SUFFIXES = {"windows": ".yml", "linux": "-linux.yml"}
CHANNEL_NAME = re.compile(r"[a-z0-9_-]{1,32}")

CONTENT_TYPES = {
    "web_bundle": "application/zip",
    "language_pack": "application/json",
    "installer": "application/octet-stream",
}
COMPATIBILITY_KEYS = {
    "client_build_ids",
    "backend_protocols",
    "pack_schema",
    "adapter_revision",
    "runtime_fingerprint",
}


def compatible_value(value):
    if value is None or isinstance(value, (str, bool)):
        return True
    if isinstance(value, int) and not isinstance(value, bool):
        return -(2**53 - 1) <= value <= 2**53 - 1
    if isinstance(value, list):
        return all(compatible_value(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and key.isascii() and compatible_value(item)
            for key, item in value.items()
        )
    return False


def public_base(settings) -> str:
    value = (settings.public_base_url or "").rstrip("/")
    parsed = urlsplit(value)
    if (
        not value
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
        or any(ord(c) < 32 or c.isspace() for c in value)
    ):
        raise DomainError("CONFIG_BLOCKED", 409, "公开下载基地址必须为绝对 HTTPS URL")
    return value


def download_suffix(platform: str, kind: str) -> str:
    if kind != "installer":
        return ""
    return {"windows": ".exe", "android": ".apk", "linux": ".AppImage"}.get(platform, "")


def canonical(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def unb64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class ReleaseService:
    def __init__(self, sessions, settings, store):
        self.sessions, self.settings, self.store = sessions, settings, store

    def private_key(self):
        try:
            key = serialization.load_pem_private_key(
                self.settings.signing_key_file.read_bytes(), password=None
            )
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError("Expected an Ed25519 signing key")
            return key
        except (OSError, ValueError, TypeError):
            raise DomainError("SIGNING_UNAVAILABLE", 503, "发行签名密钥不可用") from None

    def public_key_pem(self):
        return (
            self.private_key()
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )

    def sign(self, signed, *, key=None):
        signature = (key if key is not None else self.private_key()).sign(canonical(signed))
        return {
            "key_id": self.settings.signing_key_id,
            "alg": CHANNEL_SIGNATURE_ALGORITHM,
            "sig": b64url(signature),
        }

    @staticmethod
    def verify(envelope, public_key_pem, now=None):
        signed = ReleaseService._verify_signature(
            envelope, serialization.load_pem_public_key(public_key_pem)
        )
        now = now or int(time.time())
        if signed.get("expires_at", 0) <= now:
            raise DomainError("SIGNATURE_INVALID", 409, "渠道清单已过期")
        return signed

    @staticmethod
    def _verify_signature(envelope, key):
        if envelope.get("schema_version") != CHANNEL_SCHEMA_VERSION:
            raise DomainError("SIGNATURE_INVALID", 409, "未知渠道清单版本")
        signed = envelope.get("signed")
        signatures = envelope.get("signatures")
        if not isinstance(signed, dict) or not isinstance(signatures, list) or not signatures:
            raise DomainError("SIGNATURE_INVALID", 409, "渠道清单签名结构无效")
        for signature in signatures:
            if signature.get("alg") != CHANNEL_SIGNATURE_ALGORITHM:
                continue
            try:
                key.verify(unb64url(signature["sig"]), canonical(signed))
                break
            except (InvalidSignature, KeyError, ValueError):
                continue
        else:
            raise DomainError("SIGNATURE_INVALID", 409, "渠道清单签名无效")
        return signed

    @staticmethod
    def artifact_filename(artifact, suffix=""):
        return f"{artifact.kind}-{artifact.sha256[:12]}{suffix}"

    def artifact_url(self, artifact, suffix=""):
        if (
            getattr(artifact, "storage_backend", "local") == "r2_public"
            and getattr(artifact, "storage_key", None)
            and self.settings.r2_public_base_url
        ):
            return f"{self.settings.r2_public_base_url.rstrip('/')}/{artifact.storage_key}"
        base = public_base(self.settings)
        return f"{base}/downloads/{artifact.id}/{self.artifact_filename(artifact, suffix)}"

    def _artifact_entry(self, artifact, platform):
        return {
            "id": artifact.id,
            "kind": artifact.kind,
            "url": self.artifact_url(artifact, download_suffix(platform, artifact.kind)),
            "size": artifact.size,
            "sha256": artifact.sha256,
            "content_type": CONTENT_TYPES.get(artifact.kind, "application/octet-stream"),
        }

    @staticmethod
    def _persist_manifest(
        db,
        *,
        project_id,
        platform,
        arch,
        channel,
        sequence,
        manifest_digest,
        manifest_json,
        expires_at,
        created_at,
    ):
        existing = db.scalar(
            select(ChannelManifest.id).where(
                ChannelManifest.project_id == project_id,
                ChannelManifest.platform == platform,
                ChannelManifest.arch == arch,
                ChannelManifest.channel == channel,
                ChannelManifest.sequence == sequence,
            )
        )
        if existing is None:
            db.add(
                ChannelManifest(
                    project_id=project_id,
                    platform=platform,
                    arch=arch,
                    channel=channel,
                    sequence=sequence,
                    manifest_digest=manifest_digest,
                    manifest_json=manifest_json,
                    expires_at=expires_at,
                    created_at=created_at,
                )
            )

    def publish_channel(
        self,
        db,
        project_id,
        platform,
        arch,
        channel,
        release_version,
        artifacts,
        compatibility,
        expected_sequence,
        ttl=None,
        *,
        feed_names=None,
        release_id=None,
    ):
        release = versioning.require(
            db, project_id, release_version, platform, release_id=release_id
        )
        if (
            platform != "windows"
            and (release.release_lock or {}).get("delivery_intent") == "windows_website"
        ):
            raise DomainError("ARTIFACT_MISMATCH", 409, "Windows 安装包不能签入其他平台渠道")
        if release.state != "PUBLISHED":
            raise DomainError("PRECONDITION_FAILED", 409, "发行版本尚未发布")
        if (
            not isinstance(compatibility, dict)
            or set(compatibility) - COMPATIBILITY_KEYS
            or not compatible_value(compatibility)
        ):
            raise DomainError("CONFIG_INVALID", 422, "兼容性字段无效")
        entries = []
        selected = set((release.release_lock or {}).get("artifact_ids") or [])
        for artifact in artifacts:
            if (
                artifact.project_id != project_id
                or artifact.stage != "final"
                or artifact.visibility != "public"
                or artifact.release_id != release.id
            ):
                raise DomainError("ARTIFACT_MISMATCH", 409, "制品不属于本次发行")
            # Published releases freeze the selected set; generated feeds are derived later.
            if selected and artifact.id not in selected and artifact.kind != "update_feed":
                raise DomainError("ARTIFACT_MISMATCH", 409, "制品未被发行版本选中")
            entry = self._artifact_entry(artifact, platform)
            if feed_names and artifact.id in feed_names:
                entry["name"] = feed_names[artifact.id]
            entries.append(entry)
        head = db.get(ChannelHead, (project_id, platform, arch, channel))
        current = head.sequence if head else 0
        if expected_sequence != current:
            raise DomainError("PRECONDITION_FAILED", 412, "渠道已推进，请重新加载")
        from pydantic import ValidationError

        from l10n_platform.domain.release import SignedChannel

        now = int(time.time())
        signed = {
            "project_id": project_id,
            "platform": platform,
            "arch": arch,
            "channel": channel,
            "sequence": current + 1,
            "issued_at": now,
            "expires_at": now + (ttl or self.settings.channel_ttl_seconds),
            "release": {
                "version": release.version,
                "upstream_commit": release.source_sha,
                "build_id": release.release_lock.get("build_id") if release.release_lock else None,
                "source_digest": release.release_lock.get("source_digest")
                if release.release_lock
                else None,
            },
            "artifacts": entries,
            "compatibility": compatibility,
        }
        try:
            SignedChannel.model_validate(signed)
        except ValidationError:
            raise DomainError("CONFIG_INVALID", 422, "渠道清单参数无效") from None
        envelope = {
            "schema_version": CHANNEL_SCHEMA_VERSION,
            "signed": signed,
            "signatures": [self.sign(signed)],
        }
        self._advance_channel(db, head, envelope)
        retention.enforce(
            db,
            project_id,
            retention.effective_count(db, project_id, self.settings.release_retention_count),
            protect={release.id},
            download_lease_seconds=self.settings.download_lease_seconds,
        )
        return envelope

    def _advance_channel(self, db, head, envelope):
        signed = envelope["signed"]
        project_id, platform, arch, channel = (
            signed["project_id"],
            signed["platform"],
            signed["arch"],
            signed["channel"],
        )
        now = signed["issued_at"]
        manifest_digest = digest(envelope)
        if head is not None:
            # Preserve an upgraded head's history until its release is archived.
            old_signed = (head.manifest_json or {}).get("signed") or {}
            old_expires = old_signed.get("expires_at")
            self._persist_manifest(
                db,
                project_id=project_id,
                platform=platform,
                arch=arch,
                channel=channel,
                sequence=head.sequence,
                manifest_digest=head.manifest_digest,
                manifest_json=head.manifest_json or {},
                expires_at=old_expires if isinstance(old_expires, int) else 0,
                created_at=head.updated_at,
            )
        self._persist_manifest(
            db,
            project_id=project_id,
            platform=platform,
            arch=arch,
            channel=channel,
            sequence=signed["sequence"],
            manifest_digest=manifest_digest,
            manifest_json=envelope,
            expires_at=signed["expires_at"],
            created_at=now,
        )
        if head is None:
            db.add(
                ChannelHead(
                    project_id=project_id,
                    platform=platform,
                    arch=arch,
                    channel=channel,
                    sequence=1,
                    manifest_digest=manifest_digest,
                    manifest_json=envelope,
                    row_version=1,
                    updated_at=now,
                )
            )
        else:
            head.sequence = signed["sequence"]
            head.manifest_digest = manifest_digest
            head.manifest_json = envelope
            head.row_version += 1
            head.updated_at = now
        db.flush()

    def get_channel(self, db, project_id, platform, arch, channel):
        head = db.get(ChannelHead, (project_id, platform, arch, channel))
        return head.manifest_json if head else None

    @staticmethod
    def _generic_artifact(db, entry, release):
        artifact = db.get(Artifact, entry["id"]) if entry.get("id") else None
        if (
            artifact is None
            or artifact.project_id != release.project_id
            or artifact.release_id != release.id
            or artifact.visibility != "public"
            or artifact.stage != "final"
            or artifact.kind != entry["kind"]
            or artifact.sha256 != entry.get("sha256")
            or artifact.size != entry.get("size")
        ):
            raise DomainError("NOT_FOUND", 404, "更新制品不存在")
        return artifact

    @staticmethod
    def channel_expired(manifest):
        return manifest["signed"]["expires_at"] <= int(time.time())

    def refresh_android_channel(self, db, head):
        """Reissue the active Android head under an existing write transaction."""
        if head is None:
            return None
        manifest = head.manifest_json
        if not self.channel_expired(manifest):
            return manifest
        key = self.private_key()
        signed = self._verify_signature(manifest, key.public_key())
        if (signed["project_id"], signed["platform"], signed["arch"], signed["channel"]) != (
            head.project_id,
            "android",
            head.arch,
            head.channel,
        ) or signed["sequence"] != head.sequence:
            raise DomainError("SIGNATURE_INVALID", 409, "渠道清单与当前渠道不一致")
        release, _ = self._channel_installer(db, head.project_id, "android", signed)
        for entry in signed["artifacts"]:
            self._generic_artifact(db, entry, release)
        now = int(time.time())
        signed = {
            **signed,
            "sequence": head.sequence + 1,
            "issued_at": now,
            "expires_at": now + self.settings.channel_ttl_seconds,
        }
        envelope = {
            "schema_version": CHANNEL_SCHEMA_VERSION,
            "signed": signed,
            "signatures": [self.sign(signed, key=key)],
        }
        self._advance_channel(db, head, envelope)
        return envelope

    def _channel_installer(self, db, project_id, platform, signed):
        entries = signed.get("artifacts") or []
        installers = [entry for entry in entries if entry.get("kind") == "installer"]
        if len(installers) != 1:
            raise DomainError("NOT_FOUND", 404, "更新安装包不存在")
        installer_id = installers[0].get("id")
        installer = db.get(Artifact, installer_id) if installer_id else None
        if installer is None or not installer.release_id:
            raise DomainError("NOT_FOUND", 404, "更新安装包不存在")
        release = db.get(Release, installer.release_id)
        if (
            release is None
            or release.project_id != project_id
            or release.platform not in (platform, "legacy")
            or release.state != "PUBLISHED"
            or release.version != (signed.get("release") or {}).get("version")
        ):
            raise DomainError("NOT_FOUND", 404, "更新发行不存在")
        installer = self._generic_artifact(db, installers[0], release)
        locked = (release.release_lock or {}).get("artifact_ids") or []
        if locked and installer.id not in locked:
            raise DomainError("NOT_FOUND", 404, "更新安装包不存在")
        return release, installer

    def generic_update(self, db, project_id, platform, filename):
        """Resolve a feed or current installer from the desktop update directory."""
        platform = {"win": "windows"}.get(platform, platform)
        suffix = ELECTRON_FEED_SUFFIXES.get(platform)
        if suffix is None or platform not in RELEASE.platforms:
            raise DomainError("NOT_FOUND", 404, "更新目录不存在")
        if filename.endswith(suffix) or (platform == "linux" and filename == "linux.json"):
            return self._generic_feed(db, project_id, platform, filename, suffix)

        installer_suffix = download_suffix(platform, "installer")
        match = re.fullmatch(r"installer-([0-9a-f]{12})" + re.escape(installer_suffix), filename)
        if match:
            heads = db.scalars(
                select(ChannelHead)
                .where(
                    ChannelHead.project_id == project_id,
                    ChannelHead.platform == platform,
                    ChannelHead.arch == RELEASE.platforms[platform].channel_arch,
                )
                .order_by((ChannelHead.channel == "stable").desc(), ChannelHead.channel)
            )
            for head in heads:
                signed = head.manifest_json.get("signed") or {}
                if any(
                    entry.get("kind") == "installer"
                    and (entry.get("sha256") or "").startswith(match[1])
                    for entry in signed.get("artifacts") or []
                ):
                    _, installer = self._channel_installer(db, project_id, platform, signed)
                    return installer
        raise DomainError("NOT_FOUND", 404, "更新文件不存在")

    def _generic_feed(self, db, project_id, platform, filename, suffix):
        linux_json = filename == "linux.json"
        channel = "stable" if linux_json else filename.removesuffix(suffix)
        if not CHANNEL_NAME.fullmatch(channel):
            raise DomainError("NOT_FOUND", 404, "更新文件不存在")
        arch = RELEASE.platforms[platform].channel_arch
        manifest = self.get_channel(db, project_id, platform, arch, channel)
        if manifest is None and channel == "latest":
            # Electron defaults to latest. Existing projects publish stable by default.
            manifest = self.get_channel(db, project_id, platform, arch, "stable")
        if manifest is None:
            raise DomainError("NOT_FOUND", 404, "更新渠道不存在")
        signed = manifest.get("signed") or {}
        release, _ = self._channel_installer(db, project_id, platform, signed)
        # The publisher stores Electron YAML as latest*.yml within each channel.
        # Unnamed legacy feeds used the platform's original primary file.
        feed_name = "linux.json" if linux_json else "latest" + suffix
        legacy_name = "linux.json" if platform == "linux" else "latest.yml"
        feeds = [
            entry
            for entry in signed.get("artifacts") or []
            if entry.get("kind") == "update_feed" and entry.get("name", legacy_name) == feed_name
        ]
        if len(feeds) == 1:
            feed = self._generic_artifact(db, feeds[0], release)
            if feed.size <= self.settings.max_feed_bytes:
                return feed
        raise DomainError("NOT_FOUND", 404, "更新文件不存在")


def initialize_signing_key(path: Path):
    import os

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(
            Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        handle.flush()
        os.fsync(handle.fileno())
