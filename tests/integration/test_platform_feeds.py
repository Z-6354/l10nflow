import base64
import hashlib
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import yaml
from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.release import service, versioning
from l10n_platform.storage.models import Artifact, ChannelHead, ChannelManifest, Project
from l10n_platform.storage.transactions import write_transaction

PREFIX = "/api/admin/v1"


def installer_release(app, m3, data=b"installer-bytes", kind="installer", state="PUBLISHED"):
    with write_transaction(app.state.sessions) as db:
        release = versioning.reserve(db, m3["project_id"])
        release.state = state
        artifact = app.state.artifact_store.put(
            db, m3["project_id"], data, kind, visibility="public", release_id=release.id
        )
        return release.version, artifact.id, data


def publish(admin, m3, version, platform, artifact_id, expected=0, *, channel="stable"):
    return admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/platform-releases",
        json={
            "release_version": version,
            "platform": platform,
            "arch": "arm64-v8a" if platform == "android" else "x64",
            "channel": channel,
            "artifact_id": artifact_id,
            "compatibility": {},
            "expected_sequence": expected,
        },
    )


def test_windows_feed_binds_exact_installer_bytes(app, m3):
    admin = m3["admin"]
    version, artifact_id, data = installer_release(app, m3)
    response = publish(admin, m3, version, "windows", artifact_id)
    assert response.status_code == 200, response.text
    outcome = response.json()["data"]
    feed = outcome["feed"]
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
    assert f"version: {version}" in feed
    assert f"sha512: {digest}" in feed
    assert f"size: {len(data)}" in feed
    installer_url = next(
        item["url"]
        for item in outcome["manifest"]["signed"]["artifacts"]
        if item["kind"] == "installer"
    )
    assert f"url: {installer_url}" in feed
    assert outcome["manifest"]["signed"]["sequence"] == 1
    kinds = {item["kind"] for item in outcome["manifest"]["signed"]["artifacts"]}
    assert kinds == {"installer", "update_feed"}
    with app.state.sessions() as db:
        feed_artifact = db.get(Artifact, outcome["feed_artifact_id"])
        assert app.state.artifact_store.read(feed_artifact).decode() == feed


def test_android_version_code_is_monotonic(app, m3, client):
    admin = m3["admin"]
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled, project.page_visibility = True, "public"
    first_version, first_id, _ = installer_release(app, m3, b"apk-one")
    first = publish(admin, m3, first_version, "android", first_id)
    assert first.status_code == 200, first.text
    assert first.json()["data"]["version_code"] == 1
    payload = json.loads(first.json()["data"]["feed"])
    assert payload["version_name"] == first_version
    assert payload["version_code"] == 1
    assert payload["platform"] == "android"
    installer_url = next(
        item["url"]
        for item in first.json()["data"]["manifest"]["signed"]["artifacts"]
        if item["kind"] == "installer"
    )
    assert payload["url"] == installer_url
    second_version, second_id, _ = installer_release(app, m3, b"apk-two")
    failed = publish(admin, m3, second_version, "android", second_id, expected=0)
    assert failed.status_code == 412
    second = publish(admin, m3, second_version, "android", second_id, expected=1)
    assert second.status_code == 200, second.text
    assert second.json()["data"]["version_code"] == 2
    channel = client.get("/api/public/v1/projects/t3code/channels/android/arm64-v8a/stable.json")
    assert channel.status_code == 200, channel.text
    assert channel.json() == second.json()["data"]["manifest"]
    signed = app.state.releases.verify(channel.json(), app.state.releases.public_key_pem())
    assert signed["sequence"] == 2
    assert signed["release"]["version"] == second_version


def test_public_android_channel_renews_expired_manifest(app, m3, client, monkeypatch, tmp_path):
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled, project.page_visibility = True, "public"
    version, artifact_id, _ = installer_release(app, m3, b"apk-to-renew")
    published = publish(m3["admin"], m3, version, "android", artifact_id)
    assert published.status_code == 200, published.text
    original = published.json()["data"]["manifest"]
    previous = original["signed"]
    public_key = app.state.releases.public_key_pem()
    path = "/api/public/v1/projects/t3code/channels/android/arm64-v8a/stable.json"
    now = previous["expires_at"] + 1
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: now))
    with pytest.raises(DomainError) as expired:
        app.state.releases.verify(original, public_key, now=now)
    assert expired.value.code == "SIGNATURE_INVALID"

    with monkeypatch.context() as missing_key:
        missing_key.setattr(app.state.settings, "signing_key_file", tmp_path / "missing.pem")
        failed = client.get(path)
        assert failed.status_code == 503, failed.text
        assert failed.json()["code"] == "SIGNING_UNAVAILABLE"

    response = client.get(path)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    renewed = response.json()
    assert app.state.releases.verify(renewed, public_key, now=now) == {
        **previous,
        "sequence": previous["sequence"] + 1,
        "issued_at": now,
        "expires_at": now + app.state.settings.channel_ttl_seconds,
    }
    assert client.get(path).json() == renewed
    with app.state.sessions() as db:
        head = db.get(ChannelHead, (m3["project_id"], "android", "arm64-v8a", "stable"))
        assert head.manifest_json == renewed
        history = db.scalars(select(ChannelManifest).order_by(ChannelManifest.sequence))
        assert [item.manifest_json for item in history] == [original, renewed]


def test_linux_feed_contains_digest_and_url(app, m3):
    admin = m3["admin"]
    version, artifact_id, data = installer_release(app, m3, b"appimage")
    response = publish(admin, m3, version, "linux", artifact_id)
    assert response.status_code == 200, response.text
    payload = json.loads(response.json()["data"]["feed"])
    assert payload["version"] == version
    assert payload["sha256"] == hashlib.sha256(data).hexdigest()
    assert payload["size"] == len(data)
    assert payload["channel"] == "stable"
    installer_url = next(
        item["url"]
        for item in response.json()["data"]["manifest"]["signed"]["artifacts"]
        if item["kind"] == "installer"
    )
    assert payload["url"] == installer_url


@pytest.mark.parametrize(
    ("platform", "feed_name", "suffix"),
    [("windows", "latest.yml", ".exe"), ("linux", "latest-linux.yml", ".AppImage")],
)
def test_electron_generic_directory(app, m3, client, platform, feed_name, suffix):
    version, artifact_id, data = installer_release(app, m3)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled, project.page_visibility = True, "public"
        if platform == "windows":
            release = versioning.require(db, project.id, version)
            release.release_lock = {
                "delivery_intent": "windows_website",
                "artifact_ids": [artifact_id],
            }
    base = f"/api/public/v1/projects/t3code/updates/{platform}/"
    assert client.get(base + feed_name).status_code == 404
    response = publish(m3["admin"], m3, version, platform, artifact_id)
    assert response.status_code == 200, response.text
    release_docs = client.get(base + feed_name)
    assert release_docs.status_code == 200, release_docs.text
    assert release_docs.headers["content-type"] == "application/yaml"
    assert release_docs.headers["cache-control"] == "no-store"
    feed = yaml.safe_load(release_docs.content)
    assert feed["version"] == version
    (file,) = feed["files"]
    assert file["sha512"] == base64.b64encode(hashlib.sha512(data).digest()).decode()
    assert file["size"] == len(data)
    assert feed["path"].endswith(suffix)
    assert client.get(urlsplit(file["url"]).path).content == data
    assert client.get(base + feed["path"], headers={"Range": "bytes=0-2"}).content == data[:3]
    assert client.head(base + feed["path"]).headers["content-length"] == str(len(data))
    assert client.get(base + "other" + suffix).status_code == 404
    if platform == "linux":
        assert client.get(base + "linux.json").json()["sha256"] == hashlib.sha256(data).hexdigest()
    else:
        refreshed = publish(m3["admin"], m3, version, platform, artifact_id, expected=1)
        assert refreshed.status_code == 200, refreshed.text
        manifest = client.get("/api/public/v1/projects/t3code/channels/windows/x64/stable.json")
        signed = app.state.releases.verify(manifest.json(), app.state.releases.public_key_pem())
        assert signed["sequence"] == 2
    with write_transaction(app.state.sessions) as db:
        db.get(Project, m3["project_id"]).enabled = False
    assert client.get(base + feed_name).status_code == 404
    assert client.get(base + feed["path"]).status_code == 404


@pytest.mark.parametrize(("platform", "suffix"), [("win", ".yml"), ("linux", "-linux.yml")])
def test_electron_named_channels_use_their_own_installers(app, m3, client, platform, suffix):
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled, project.page_visibility = True, "public"
    base = f"/api/public/v1/projects/t3code/updates/{platform}/"
    release_platform = "windows" if platform == "win" else platform
    versions = {}
    for channel in ("stable", "nightly", "latest"):
        if channel == "latest":
            fallback = client.get(base + "latest" + suffix)
            assert fallback.status_code == 200, fallback.text
            assert yaml.safe_load(fallback.content)["version"] == versions["stable"]
        else:
            assert client.get(base + channel + suffix).status_code == 404
        data = channel.encode()
        version, artifact_id, _ = installer_release(app, m3, data)
        published = publish(
            m3["admin"], m3, version, release_platform, artifact_id, channel=channel
        )
        assert published.status_code == 200, published.text
        response = client.get(base + channel + suffix)
        assert response.status_code == 200, response.text
        feed = yaml.safe_load(response.content)
        assert feed["version"] == version
        assert client.get(urlsplit(feed["files"][0]["url"]).path).content == data
        assert client.get(base + feed["path"]).content == data
        versions[channel] = version
    stable_feed = client.get(base + "stable" + suffix)
    assert yaml.safe_load(stable_feed.content)["version"] == versions["stable"]
    assert client.get(base + "missing" + suffix).status_code == 404


def test_latest_release_compatibility_returns_platform_published_version(app, m3, client):
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled, project.page_visibility = True, "public"
        windows = versioning.reserve(db, project.id, "windows")
        windows.state, windows.published_at = "PUBLISHED", 10
        versioning.reserve(db, project.id, "windows")
        linux = versioning.reserve(db, project.id, "linux")
        linux.state, linux.published_at = "PUBLISHED", 20
        linux = versioning.reserve(db, project.id, "linux")
        linux.state, linux.published_at = "PUBLISHED", 30
        linux_version = linux.version
    path = "/api/public/v1/projects/t3code/releases/latest"
    assert client.get(path).json()["tag_name"] == f"v{linux_version}"
    response = client.get(path, params={"platform": "windows"})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "tag_name": "v1.0.1",
        "name": "1.0.1",
        "draft": False,
        "prerelease": False,
    }
    assert client.get(path, params={"platform": "android"}).status_code == 404


def test_platform_publish_requires_published_release_and_installer(app, m3):
    admin = m3["admin"]
    version, artifact_id, _ = installer_release(app, m3, state="RESERVED")
    response = publish(admin, m3, version, "windows", artifact_id)
    assert response.status_code == 409
    version, artifact_id, _ = installer_release(app, m3, kind="web_bundle")
    response = publish(admin, m3, version, "windows", artifact_id)
    assert response.status_code == 409
    assert response.json()["code"] == "ARTIFACT_MISMATCH"
    with app.state.sessions() as db:
        assert db.scalar(select(Artifact).where(Artifact.kind == "update_feed")) is None


def test_platform_feed_does_not_load_installer_bytes(app, m3, monkeypatch):
    admin = m3["admin"]
    version, artifact_id, data = installer_release(app, m3)
    response = publish(admin, m3, version, "windows", artifact_id)

    def fail(artifact):
        raise AssertionError("platform feed must hash the file in place")

    monkeypatch.setattr(app.state.artifact_store, "read", fail)
    response = publish(admin, m3, version, "windows", artifact_id, expected=1)
    assert response.status_code == 200, response.text
    feed = response.json()["data"]["feed"]
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
    assert f"sha512: {digest}" in feed


def test_android_manual_approval_signs_before_exposing_artifact(app, m3, tmp_path):
    admin = m3["admin"]
    source_sha = "a" * 40
    with write_transaction(app.state.sessions) as db:
        release = versioning.reserve(db, m3["project_id"])
        release.source_sha = source_sha
        artifact = app.state.artifact_store.put(
            db,
            m3["project_id"],
            b"apk-manual",
            "installer",
            visibility="private",
            stage="final",
            release_id=release.id,
            candidate_sha=source_sha,
        )
        release.release_lock = {
            "delivery_intent": "android_website",
            "hosted_download": {
                "artifact_id": artifact.id,
                "sha256": artifact.sha256,
                "kind": artifact.kind,
                "candidate_sha": source_sha,
                "name": "app-release.apk",
            },
        }
        project = db.get(Project, m3["project_id"])
        project.page_visibility = "public"
        project.enabled = True
        version, artifact_id = release.version, artifact.id
    app.state.settings.signing_key_file = tmp_path / "missing.pem"
    response = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/releases/{version}/publish",
        json={"artifact_ids": [artifact_id], "source_sha": source_sha},
    )
    assert response.status_code == 503
    with app.state.sessions() as db:
        release = versioning.require(db, m3["project_id"], version)
        assert release.state == "RESERVED"
        assert db.get(Artifact, artifact_id).visibility == "private"


def test_channel_rejects_float_compatibility_values(app, m3):
    version, artifact_id, _ = installer_release(app, m3, b"compatibility")
    response = m3["admin"].post(
        f"{PREFIX}/projects/{m3['project_id']}/platform-releases",
        json={
            "release_version": version,
            "platform": "android",
            "arch": "arm64-v8a",
            "channel": "stable",
            "artifact_id": artifact_id,
            "compatibility": {"pack_schema": {"version": 1e-6}},
            "expected_sequence": 0,
        },
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("compatibility", [{"pack_schema": 2**53}, {"pack_💥": "x"}])
def test_channel_rejects_cross_runtime_compatibility_values(app, m3, compatibility):
    version, artifact_id, _ = installer_release(app, m3, b"compatibility-boundary")
    response = m3["admin"].post(
        f"{PREFIX}/projects/{m3['project_id']}/platform-releases",
        json={
            "release_version": version,
            "platform": "android",
            "arch": "arm64-v8a",
            "channel": "stable",
            "artifact_id": artifact_id,
            "compatibility": compatibility,
            "expected_sequence": 0,
        },
    )
    assert response.status_code == 422, response.text


def _seed_hosted_publish_run(app, admin, project_id, platform, payload, *, mode="automatic"):
    import time

    from l10n_platform.adapters.github.trusted_hosted_workflow import (
        BUILD_ARCHES,
        BUILD_KINDS,
        WORKFLOWS,
        output_name,
    )
    from l10n_platform.domain.config import digest
    from l10n_platform.storage.models import BuildJob, Run, RunStep

    config_resp = admin.post(
        f"{PREFIX}/projects/{project_id}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={
            "schema_version": 1,
            "content": {"enabled": True, "release_publish_mode": mode},
        },
    )
    assert config_resp.status_code == 201, config_resp.text

    source_sha = "a" * 40
    candidate_sha = "b" * 40
    now = int(time.time())
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.platforms = [platform]
        project.page_visibility = "public"
        project.enabled = True
        release = versioning.reserve(db, project_id, platform)
        release.release_lock = {"delivery_intent": f"{platform}_website"}
        artifact = app.state.artifact_store.put(
            db,
            project_id,
            payload,
            BUILD_KINDS[platform],
            visibility="private",
            stage="final",
            release_id=release.id,
            candidate_sha=candidate_sha,
        )
        job = BuildJob(
            project_id=project_id,
            release_id=release.id,
            platform=platform,
            arch=BUILD_ARCHES[platform],
            candidate_sha=candidate_sha,
            toolchain_digest=digest({"workflow": WORKFLOWS[platform]}),
            kind=BUILD_KINDS[platform],
            state="VERIFIED",
            attempts=1,
            result_json={
                "artifacts": [
                    {
                        "artifact_id": artifact.id,
                        "sha256": artifact.sha256,
                        "logical_name": output_name(platform, release.version),
                    }
                ],
                "actions": {
                    "candidate_sha": candidate_sha,
                    "workflow_sha": "c" * 40,
                    "dispatch_id": "d" * 32,
                    "actions_run_id": 77,
                },
            },
            created_at=now,
            updated_at=now,
        )
        db.add(job)
        db.flush()
        run = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="RUNNING",
            phase="PUBLISH",
            lease_token=1,
            lease_expires_at=now + 600,
            spec={
                "scheduled_platform": platform,
                "source_head": source_sha,
                f"{platform}_build": {
                    "job_id": job.id,
                    "version": release.version,
                    "submitted": {
                        "candidate_sha": candidate_sha,
                        "dispatch_plan": {"workflow_sha": "c" * 40, "dispatch_id": "d" * 32},
                    },
                },
            },
            created_at=now,
            updated_at=now,
        )
        db.add(run)
        db.flush()
        db.add(
            RunStep(
                run_id=run.id,
                project_id=project_id,
                name=f"{platform.upper()}_BUILD",
                position=1,
                state="SUCCEEDED",
                result={"job_id": job.id, "state": "VERIFIED", "artifact_id": artifact.id},
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        version, artifact_id, run_id = release.version, artifact.id, run.id
    app.state.runs.candidate_delivery = SimpleNamespace(
        authorize_receipt=lambda *args, **kwargs: None
    )
    return run_id, version, artifact_id


def test_android_hosted_approval_locks_build_candidate_and_signs_upstream(app, m3, client):
    from l10n_platform.application.run_service import RunDeferred

    admin, project_id = m3["admin"], m3["project_id"]
    run_id, version, artifact_id = _seed_hosted_publish_run(
        app, admin, project_id, "android", b"hosted-apk", mode="manual"
    )
    with pytest.raises(RunDeferred, match="ANDROID_APPROVAL_PENDING"):
        app.state.runs._publish_android(run_id, 1)

    upstream, candidate = "a" * 40, "b" * 40
    url = f"{PREFIX}/projects/{project_id}/releases/{version}/publish"
    body = {"platform": "android", "artifact_ids": [artifact_id], "source_sha": upstream}
    assert admin.post(url, json={**body, "source_sha": candidate}).status_code == 409
    with write_transaction(app.state.sessions) as db:
        db.get(Artifact, artifact_id).candidate_sha = "c" * 40
    assert admin.post(url, json=body).status_code == 409
    with write_transaction(app.state.sessions) as db:
        db.get(Artifact, artifact_id).candidate_sha = candidate
    approved = admin.post(url, json=body)
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["source_sha"] == upstream
    assert admin.post(url, json=body).status_code == 200
    channel = client.get("/api/public/v1/projects/t3code/channels/android/arm64-v8a/stable.json")
    signed = app.state.releases.verify(channel.json(), app.state.releases.public_key_pem())
    assert signed["release"]["upstream_commit"] == upstream
    public = client.get("/api/public/v1/projects/t3code").json()["data"]["current_releases"]
    assert public[0]["source_sha"] == upstream

    # Simulate a pre-fix release row and verify that reading it leaves the receipt intact.
    with write_transaction(app.state.sessions) as db:
        versioning.require(db, project_id, version, "android").source_sha = candidate
    historical = client.get("/api/public/v1/projects/t3code").json()["data"]["current_releases"]
    assert historical[0]["source_sha"] == upstream
    channel_url = "/api/public/v1/projects/t3code/channels/android/arm64-v8a/stable.json"
    assert client.get(channel_url).json() == channel.json()
    with app.state.sessions() as db:
        assert versioning.require(db, project_id, version, "android").source_sha == candidate


def test_android_publish_retry_renews_only_its_active_release(app, m3, monkeypatch):
    run_id, _, _ = _seed_hosted_publish_run(
        app, m3["admin"], m3["project_id"], "android", b"hosted-apk"
    )
    first = app.state.runs._publish_android(run_id, 1)["manifest"]
    now = first["signed"]["expires_at"] + 1
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: now))
    renewed = app.state.runs._publish_android(run_id, 1)["manifest"]
    assert renewed["signed"]["sequence"] == 2
    assert renewed["signed"]["artifacts"] == first["signed"]["artifacts"]
    assert app.state.runs._publish_android(run_id, 1)["manifest"] == renewed

    with write_transaction(app.state.sessions) as db:
        release = versioning.reserve(db, m3["project_id"], "android")
        release.state = "PUBLISHED"
        artifact = app.state.artifact_store.put(
            db,
            release.project_id,
            b"new-apk",
            "installer",
            visibility="public",
            release_id=release.id,
        )
        version, artifact_id = release.version, artifact.id
    published = publish(m3["admin"], m3, version, "android", artifact_id, expected=2)
    assert published.status_code == 200, published.text
    latest = published.json()["data"]["manifest"]
    assert published.json()["data"]["version_code"] == 2
    assert app.state.runs._publish_android(run_id, 1)["manifest"] == renewed
    with app.state.sessions() as db:
        assert (
            app.state.releases.get_channel(db, m3["project_id"], "android", "arm64-v8a", "stable")
            == latest
        )


@pytest.mark.parametrize(
    ("platform", "arch", "payload"),
    [
        ("web", "any", b"web-bundle-bytes"),
        ("linux", "x64", b"linux-appimage-bytes"),
    ],
)
def test_hosted_web_and_linux_publish_signed_channels_and_survive_retries(
    app, m3, client, tmp_path, platform, arch, payload
):
    from l10n_platform.updater import verify_manifest

    run_id, version, artifact_id = _seed_hosted_publish_run(
        app, m3["admin"], m3["project_id"], platform, payload, mode="automatic"
    )
    first = app.state.runs._publish_windows(run_id, 1, platform=platform)
    second = app.state.runs._publish_windows(run_id, 1, platform=platform)
    assert first["state"] == second["state"] == "PUBLISHED"
    assert first["manifest"]["signed"]["sequence"] == 1
    assert second["manifest"]["signed"]["sequence"] == 1

    channel = client.get(f"/api/public/v1/projects/t3code/channels/{platform}/{arch}/stable.json")
    assert channel.status_code == 200, channel.text
    public_pem = tmp_path / "release-public.pem"
    public_pem.write_bytes(app.state.releases.public_key_pem())
    signed = verify_manifest(channel.content, public_pem, platform=platform)
    assert signed["sequence"] == 1
    assert signed["release"]["upstream_commit"] == "a" * 40
    assert signed["release"]["version"] == version
    expected_kind = "web_bundle" if platform == "web" else "installer"
    entry = next(item for item in signed["artifacts"] if item["kind"] == expected_kind)
    assert entry["id"] == artifact_id
    assert entry["sha256"] == hashlib.sha256(payload).hexdigest()
    if platform == "linux":
        feed_entry = next(item for item in signed["artifacts"] if item["kind"] == "update_feed")
        assert json.loads(client.get(feed_entry["url"]).text)["version"] == version


@pytest.mark.parametrize(
    ("platform", "arch", "payload"),
    [
        ("web", "any", b"web-manual-bytes"),
        ("linux", "x64", b"linux-manual-bytes"),
    ],
)
def test_hosted_web_and_linux_manual_publish_signs_channel_and_rolls_back_on_missing_key(
    app, m3, client, tmp_path, platform, arch, payload
):
    run_id, version, artifact_id = _seed_hosted_publish_run(
        app, m3["admin"], m3["project_id"], platform, payload, mode="manual"
    )
    waiting = app.state.runs._publish_windows(run_id, 1, platform=platform)
    assert waiting["state"] == "AWAITING_APPROVAL"
    assert (
        client.get(
            f"/api/public/v1/projects/t3code/channels/{platform}/{arch}/stable.json"
        ).status_code
        == 404
    )

    real_key = app.state.settings.signing_key_file
    app.state.settings.signing_key_file = tmp_path / "missing-signing.pem"
    failed = m3["admin"].post(
        f"{PREFIX}/projects/{m3['project_id']}/releases/{version}/publish",
        json={"platform": platform, "artifact_ids": [artifact_id]},
    )
    assert failed.status_code == 503
    with app.state.sessions() as db:
        release = versioning.require(db, m3["project_id"], version, platform)
        assert release.state == "RESERVED"
        assert db.get(Artifact, artifact_id).visibility == "private"

    app.state.settings.signing_key_file = real_key
    published = m3["admin"].post(
        f"{PREFIX}/projects/{m3['project_id']}/releases/{version}/publish",
        json={"platform": platform, "artifact_ids": [artifact_id]},
    )
    assert published.status_code == 200, published.text
    replay = m3["admin"].post(
        f"{PREFIX}/projects/{m3['project_id']}/releases/{version}/publish",
        json={"platform": platform, "artifact_ids": [artifact_id]},
    )
    assert replay.status_code == 200, replay.text
    assert app.state.runs._publish_windows(run_id, 1, platform=platform)["state"] == "PUBLISHED"

    channel = client.get(f"/api/public/v1/projects/t3code/channels/{platform}/{arch}/stable.json")
    assert channel.status_code == 200, channel.text
    assert channel.json()["signed"]["sequence"] == 1
    assert channel.json()["signed"]["release"]["version"] == version


def test_public_project_includes_older_platform_and_orders_by_published_at(app, client, m3):
    from l10n_platform.storage.models import Project, Release
    from l10n_platform.storage.transactions import write_transaction

    project_id = m3["project_id"]
    with write_transaction(app.state.sessions) as db:
        proj = db.get(Project, project_id)
        proj.page_visibility = "public"
        proj.enabled = True
        proj.platforms = ["web", "linux", "windows"]
        proj_slug = proj.slug
        db.add(
            Release(
                project_id=project_id,
                platform="windows",
                version="1.0.1",
                source_sha="w" * 40,
                state="PUBLISHED",
                created_at=100,
                published_at=100,
            )
        )
        for i in range(1, 23):
            db.add(
                Release(
                    project_id=project_id,
                    platform="web",
                    version=f"1.0.{i}",
                    source_sha="b" * 40,
                    state="PUBLISHED",
                    created_at=200 + i,
                    published_at=200 + i,
                )
            )
        # Same-second creation for linux 1.0.1 and 1.0.2, but 1.0.2 published later.
        db.add(
            Release(
                id="ffffffff-ffff-ffff-ffff-ffffffffffff",
                project_id=project_id,
                platform="linux",
                version="1.0.1",
                source_sha="c" * 40,
                state="PUBLISHED",
                created_at=500,
                published_at=500,
            )
        )
        db.add(
            Release(
                id="00000000-0000-0000-0000-000000000001",
                project_id=project_id,
                platform="linux",
                version="1.0.2",
                source_sha="d" * 40,
                state="PUBLISHED",
                created_at=500,
                published_at=501,
            )
        )

    page = client.get(f"/api/public/v1/projects/{proj_slug}")
    assert page.status_code == 200, page.text
    releases = page.json()["data"]["current_releases"]
    by_platform = {}
    for item in releases:
        by_platform.setdefault(item["platform"], item)
    assert "windows" in by_platform
    assert by_platform["windows"]["version"] == "1.0.1"
    assert by_platform["linux"]["version"] == "1.0.2"
    stamps = [item["published_at"] or item["created_at"] for item in releases]
    assert stamps == sorted(stamps, reverse=True)
