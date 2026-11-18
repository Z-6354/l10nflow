import pytest
from sqlalchemy import func, select

from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.storage.models import Artifact, DownloadEvent, Project, Release
from l10n_platform.storage.transactions import write_transaction

PREFIX = "/api/admin/v1"
PUBLIC = "/api/public/v1"


def make_release(app, project_id, *, state="PUBLISHED"):
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.enabled, project.page_visibility = True, "public"
        release = versioning.reserve(db, project_id)
        release.state = state
        release.source_sha = "a" * 40
        release.release_lock = {"source_digest": "sha256:source", "build_id": "build-1"}
        store = app.state.artifact_store
        public = store.put(
            db, project_id, b"0123456789", "web_bundle", visibility="public", release_id=release.id
        )
        private = store.put(
            db,
            project_id,
            b"private-data",
            "language_pack",
            visibility="private",
            release_id=release.id,
        )
        return release.id, release.version, public.id, private.id


def publish(app, project_id, version, artifact_ids, expected=0, ttl=None):
    with write_transaction(app.state.sessions) as db:
        artifacts = [db.get(Artifact, identity) for identity in artifact_ids]
        return app.state.releases.publish_channel(
            db,
            project_id,
            "web",
            "x64",
            "stable",
            version,
            artifacts,
            {"client_build_ids": [], "pack_schema": 1},
            expected,
            ttl,
        )


def test_artifact_store_is_content_addressed_and_detects_tampering(app, m3):
    with write_transaction(app.state.sessions) as db:
        first = app.state.artifact_store.put(db, m3["project_id"], b"payload", "web_bundle")
        second = app.state.artifact_store.put(db, m3["project_id"], b"payload", "web_bundle")
    assert first.sha256 == second.sha256
    assert app.state.artifact_store.read(first) == b"payload"
    app.state.artifact_store.path_for(first).write_bytes(b"tampered")
    with pytest.raises(DomainError) as error:
        app.state.artifact_store.read(first)
    assert error.value.code == "ARTIFACT_MISMATCH"


def test_version_reservation_is_monotonic(app, m3):
    with write_transaction(app.state.sessions) as db:
        first = versioning.reserve(db, m3["project_id"])
        second = versioning.reserve(db, m3["project_id"])
    assert (first.version, second.version) == ("1.0.1", "1.0.2")


def test_channel_manifest_signature_sequence_and_expiry(app, m3):
    _, version, public_id, _ = make_release(app, m3["project_id"])
    envelope = publish(app, m3["project_id"], version, [public_id])
    signed = app.state.releases.verify(envelope, app.state.releases.public_key_pem())
    assert signed["sequence"] == 1
    assert signed["release"]["version"] == version
    assert (
        signed["artifacts"][0]["sha256"] == "sha256" or len(signed["artifacts"][0]["sha256"]) == 64
    )
    with pytest.raises(DomainError):
        publish(app, m3["project_id"], version, [public_id], expected=0)
    second = publish(app, m3["project_id"], version, [public_id], expected=1)
    assert second["signed"]["sequence"] == 2
    expired = publish(app, m3["project_id"], version, [public_id], expected=2, ttl=1)
    with pytest.raises(DomainError):
        app.state.releases.verify(
            expired,
            app.state.releases.public_key_pem(),
            now=int(expired["signed"]["expires_at"]) + 1,
        )
    tampered = {
        "schema_version": 1,
        "signed": dict(envelope["signed"], sequence=99),
        "signatures": envelope["signatures"],
    }
    with pytest.raises(DomainError):
        app.state.releases.verify(tampered, app.state.releases.public_key_pem())
    with pytest.raises(DomainError):
        app.state.releases.verify(
            {**envelope, "schema_version": 2}, app.state.releases.public_key_pem()
        )


def test_channel_publish_requires_published_release_and_public_artifacts(app, m3):
    _, version, public_id, private_id = make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        db.scalar(select(Release).where(Release.project_id == m3["project_id"])).state = "RESERVED"
    with pytest.raises(DomainError):
        publish(app, m3["project_id"], version, [public_id])
    with write_transaction(app.state.sessions) as db:
        db.scalar(select(Release).where(Release.project_id == m3["project_id"])).state = "PUBLISHED"
    with pytest.raises(DomainError):
        publish(app, m3["project_id"], version, [private_id])


def test_public_project_release_and_channel_visibility(app, m3, client):
    _, version, public_id, private_id = make_release(app, m3["project_id"])
    publish(app, m3["project_id"], version, [public_id])
    project = client.get(f"{PUBLIC}/projects/t3code")
    assert project.status_code == 200
    data = project.json()["data"]
    assert [item["version"] for item in data["current_releases"]] == [version]
    assert [item["id"] for item in data["current_releases"][0]["files"]] == [public_id]
    assert client.get(f"{PUBLIC}/projects/t3code/releases/{version}").status_code == 200
    channel = client.get(f"{PUBLIC}/projects/t3code/channels/web/x64/stable.json")
    assert channel.status_code == 200
    assert channel.json()["signed"]["sequence"] == 1
    with write_transaction(app.state.sessions) as db:
        db.get(Project, m3["project_id"]).page_visibility = "private"
    assert client.get(f"{PUBLIC}/projects/t3code").status_code == 404
    assert client.get(f"{PUBLIC}/projects/t3code/channels/web/x64/stable.json").status_code == 404
    with write_transaction(app.state.sessions) as db:
        db.get(Project, m3["project_id"]).page_visibility = "public"
    assert client.get(f"/downloads/{private_id}/private").status_code == 404


def test_downloads_support_etag_range_head_and_events(app, m3, client):
    _, version, public_id, _ = make_release(app, m3["project_id"])
    publish(app, m3["project_id"], version, [public_id])
    url = f"/downloads/{public_id}/bundle"
    full = client.get(url)
    assert full.status_code == 200
    assert full.content == b"0123456789"
    assert full.headers["accept-ranges"] == "bytes"
    etag = full.headers["etag"]
    assert etag.startswith('"') and len(etag) == 66
    assert client.get(url, headers={"If-None-Match": etag}).status_code == 304
    part = client.get(url, headers={"Range": "bytes=2-4"})
    assert part.status_code == 206
    assert part.content == b"234"
    assert part.headers["content-range"] == "bytes 2-4/10"
    suffix = client.get(url, headers={"Range": "bytes=-3"})
    assert suffix.status_code == 206 and suffix.content == b"789"
    bad = client.get(url, headers={"Range": "bytes=20-30"})
    assert bad.status_code == 416
    assert bad.headers["content-range"] == "bytes */10"
    head = client.head(url)
    assert head.status_code == 200 and head.headers["content-length"] == "10"
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(DownloadEvent)) == 5


def test_admin_release_and_channel_endpoints(app, m3):
    admin = m3["admin"]
    first = admin.post(f"{PREFIX}/projects/{m3['project_id']}/releases")
    assert first.status_code == 201
    version = first.json()["data"]["version"]
    assert version == "1.0.1"
    with write_transaction(app.state.sessions) as db:
        release = db.scalar(select(Release).where(Release.project_id == m3["project_id"]))
        release.state = "PUBLISHED"
        artifact = app.state.artifact_store.put(
            db,
            m3["project_id"],
            b"bundle",
            "web_bundle",
            visibility="public",
            release_id=release.id,
        )
        artifact_id = artifact.id
    published = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/channels/web/x64/stable",
        json={
            "release_version": version,
            "artifact_ids": [artifact_id],
            "compatibility": {},
            "expected_sequence": 0,
        },
    )
    assert published.status_code == 200, published.text
    assert published.json()["data"]["signed"]["sequence"] == 1
    listing = admin.get(f"{PREFIX}/projects/{m3['project_id']}/releases")
    assert [row["version"] for row in listing.json()["data"]] == [version]
    current = admin.get(f"{PREFIX}/projects/{m3['project_id']}/channels/web/x64/stable")
    assert current.json()["data"]["signed"]["sequence"] == 1


def test_template_preview_endpoint(app, m3):
    response = m3["admin"].post(
        f"{PREFIX}/templates/localization-readme/1.0.0/preview",
        json={"project_id": m3["project_id"], "release_version": "1.0.1"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert "# T3 Code 汉化说明" in data["text"]
    assert data["path"] == "汉化.md"
    assert data["digest"].startswith("sha256:")


def test_download_rejects_tampered_content_before_serving(app, m3, client):
    _, version, public_id, _ = make_release(app, m3["project_id"])
    publish(app, m3["project_id"], version, [public_id])
    with app.state.sessions() as db:
        artifact = db.get(Artifact, public_id)
    app.state.artifact_store.path_for(artifact).write_bytes(b"XXXXXXXXXX")
    url = f"/downloads/{public_id}/bundle"
    response = client.get(url)
    assert response.status_code == 409
    assert response.json()["code"] == "ARTIFACT_MISMATCH"
    assert b"XXXXXXXXXX" not in response.content
    conditional = client.get(url, headers={"If-None-Match": f'"{artifact.sha256}"'})
    assert conditional.status_code == 409
    assert client.head(url).status_code == 409


@pytest.mark.parametrize(
    "header",
    [
        "bytes=2-nope",
        "bytes=2-4-6",
        "bytes=2",
        "bytes=-",
        "bytes=",
        "bytes=0-1,3-4",
        "bytes=" + "9" * 4500 + "-",
        "bytes=0-" + "9" * 4500,
        "bytes=-" + "9" * 4500,
    ],
)
def test_invalid_range_syntax_returns_416(app, m3, client, header):
    _, version, public_id, _ = make_release(app, m3["project_id"])
    publish(app, m3["project_id"], version, [public_id])
    response = client.get(f"/downloads/{public_id}/bundle", headers={"Range": header})
    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */10"


@pytest.mark.parametrize(
    "base",
    [
        "http://downloads.example.test",
        "https://user:pass@downloads.example.test",
        "https://downloads.example.test/base?x=1",
        "https://downloads.example.test/base#fragment",
        "relative/path",
    ],
)
def test_invalid_public_base_blocks_channel_without_advancing(app, m3, base):
    from l10n_platform.storage.models import ChannelHead

    _, version, public_id, _ = make_release(app, m3["project_id"])
    m3["settings"].public_base_url = base
    with pytest.raises(DomainError) as error:
        publish(app, m3["project_id"], version, [public_id])
    assert error.value.code == "CONFIG_BLOCKED"
    with app.state.sessions() as db:
        assert db.get(ChannelHead, (m3["project_id"], "web", "x64", "stable")) is None
    m3["settings"].public_base_url = "https://downloads.example.test"
    envelope = publish(app, m3["project_id"], version, [public_id])
    assert envelope["signed"]["sequence"] == 1


def test_admin_promotes_publishes_and_lists_release_artifacts(app, m3):
    admin = m3["admin"]
    project_id = m3["project_id"]
    reserved = admin.post(f"{PREFIX}/projects/{project_id}/releases")
    assert reserved.status_code == 201, reserved.text
    release = reserved.json()["data"]
    with write_transaction(app.state.sessions) as db:
        unsigned = app.state.artifact_store.put(
            db,
            project_id,
            b"bundle-bytes",
            "web_bundle",
            visibility="private",
            release_id=release["id"],
            stage="unsigned",
        )
        unsigned_id = unsigned.id
    listed = admin.get(
        f"{PREFIX}/projects/{project_id}/artifacts?release_version={release['version']}"
    )
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()["data"]] == [unsigned_id]
    promoted = admin.post(
        f"{PREFIX}/projects/{project_id}/artifacts/{unsigned_id}/promote",
        json={"visibility": "public"},
    )
    assert promoted.status_code == 200, promoted.text
    final = promoted.json()["data"]
    assert final["stage"] == "final" and final["visibility"] == "public"
    assert final["sha256"] == listed.json()["data"][0]["sha256"]

    missing_source = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [final["id"]]},
    )
    assert missing_source.status_code == 422
    published = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [final["id"]], "source_sha": "b" * 40},
    )
    assert published.status_code == 200, published.text
    assert published.json()["data"]["state"] == "PUBLISHED"
    assert published.json()["data"]["source_sha"] == "b" * 40

    channel = admin.post(
        f"{PREFIX}/projects/{project_id}/channels/web/x64/stable",
        json={
            "release_version": release["version"],
            "artifact_ids": [final["id"]],
            "compatibility": {},
            "expected_sequence": 0,
        },
    )
    assert channel.status_code == 200, channel.text
    channels = admin.get(f"{PREFIX}/projects/{project_id}/channels")
    assert channels.status_code == 200
    assert channels.json()["data"][0]["sequence"] == 1
    assert channels.json()["data"][0]["version"] == release["version"]


def test_publish_rejects_unsigned_or_foreign_artifacts(app, m3):
    admin = m3["admin"]
    project_id = m3["project_id"]
    release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
    with write_transaction(app.state.sessions) as db:
        unsigned = app.state.artifact_store.put(
            db,
            project_id,
            b"unsigned",
            "web_bundle",
            release_id=release["id"],
            stage="unsigned",
        )
        unsigned_id = unsigned.id
    response = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [unsigned_id], "source_sha": "c" * 40},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "ARTIFACT_MISMATCH"
    assert (
        admin.post(
            f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
            json={"artifact_ids": ["00000000-0000-0000-0000-000000000000"], "source_sha": "c" * 40},
        ).status_code
        == 409
    )
