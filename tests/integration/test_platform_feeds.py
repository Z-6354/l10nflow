import base64
import hashlib
import json

import pytest
from sqlalchemy import select

from l10n_platform.release import versioning
from l10n_platform.storage.models import Artifact, Project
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


def publish(admin, m3, version, platform, artifact_id, expected=0):
    return admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/platform-releases",
        json={
            "release_version": version,
            "platform": platform,
            "arch": "x64",
            "channel": "stable",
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


def test_android_version_code_is_monotonic(app, m3):
    admin = m3["admin"]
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
    assert second.json()["data"]["manifest"]["signed"]["sequence"] == 2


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
