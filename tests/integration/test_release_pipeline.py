import hashlib
import json
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from jsonschema import validate
from sqlalchemy import func, select

from l10n_platform.artifacts.maintenance import prune
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import RELEASE
from l10n_platform.release import retention, versioning
from l10n_platform.storage.models import (
    Artifact,
    ChannelHead,
    ChannelManifest,
    DownloadEvent,
    Project,
    Release,
    RepositoryBinding,
    Run,
    RunStep,
    new_id,
)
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
    envelope = published.json()["data"]
    assert envelope["signed"]["sequence"] == 1
    schema_path = Path(__file__).resolve().parents[2] / "schemas/channel-manifest.v1.json"
    validate(envelope, json.loads(schema_path.read_text(encoding="utf-8")))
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


def bind_source(app, project_id, sha):
    with write_transaction(app.state.sessions) as db:
        db.add(
            RepositoryBinding(
                project_id=project_id,
                role="source",
                github_repo_id=900000 + int(sha[:4], 16),
                owner="test-owner",
                name="t3code-localization",
                url="https://github.com/test-owner/t3code-localization",
                verified_refs={"refs/heads/main": sha},
                source_digest="sha256:" + "d" * 64,
                head_ref="refs/heads/main",
                head_sha=sha,
            )
        )


def test_admin_promotes_publishes_and_lists_release_artifacts(app, m3, client):
    admin = m3["admin"]
    project_id = m3["project_id"]
    source_sha = "b" * 40
    bind_source(app, project_id, source_sha)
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
            candidate_sha=source_sha,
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
    assert final["candidate_sha"] == source_sha
    again = admin.post(
        f"{PREFIX}/projects/{project_id}/artifacts/{unsigned_id}/promote",
        json={"visibility": "public"},
    )
    assert again.status_code == 200
    assert again.json()["data"]["id"] == final["id"]
    assert client.get(f"/downloads/{final['id']}/bundle").status_code == 404

    published = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [final["id"]]},
    )
    assert published.status_code == 200, published.text
    assert published.json()["data"]["state"] == "PUBLISHED"
    assert published.json()["data"]["source_sha"] == source_sha
    assert client.get(f"/downloads/{final['id']}/bundle").status_code == 200
    republish = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [final["id"]]},
    )
    assert republish.status_code == 200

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
    source_sha = "c" * 40
    bind_source(app, project_id, source_sha)
    release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
    with write_transaction(app.state.sessions) as db:
        unsigned = app.state.artifact_store.put(
            db,
            project_id,
            b"unsigned",
            "web_bundle",
            release_id=release["id"],
            stage="unsigned",
            candidate_sha=source_sha,
        )
        unsigned_id = unsigned.id
    response = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [unsigned_id], "source_sha": source_sha},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "ARTIFACT_MISMATCH"
    assert (
        admin.post(
            f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
            json={
                "artifact_ids": ["00000000-0000-0000-0000-000000000000"],
                "source_sha": source_sha,
            },
        ).status_code
        == 409
    )
    mismatch = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [unsigned_id], "source_sha": "e" * 40},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "SOURCE_CONFLICT"


def test_publish_requires_build_artifact_and_freezes_selection(app, m3, client):
    admin = m3["admin"]
    project_id = m3["project_id"]
    source_sha = "f" * 40
    bind_source(app, project_id, source_sha)
    release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
    with write_transaction(app.state.sessions) as db:
        unbuilt = app.state.artifact_store.put(
            db,
            project_id,
            b"docs-only",
            "web_bundle",
            visibility="public",
            release_id=release["id"],
            stage="final",
        )
    rejected = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [unbuilt.id]},
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "ARTIFACT_MISMATCH"

    with write_transaction(app.state.sessions) as db:
        built = app.state.artifact_store.put(
            db,
            project_id,
            b"built",
            "web_bundle",
            visibility="public",
            release_id=release["id"],
            stage="final",
            candidate_sha=source_sha,
        )
        built_id = built.id
        extra = app.state.artifact_store.put(
            db,
            project_id,
            b"extra",
            "language_pack",
            visibility="public",
            release_id=release["id"],
            stage="final",
            candidate_sha=source_sha,
        )
        extra_id = extra.id
    published = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [built_id]},
    )
    assert published.status_code == 200, published.text
    with write_transaction(app.state.sessions) as db:
        db.get(Project, project_id).enabled = True
        db.get(Project, project_id).page_visibility = "public"
    public = client.get("/api/public/v1/projects/t3code")
    assert public.status_code == 200
    files = public.json()["data"]["current_releases"][0]["files"]
    assert [row["id"] for row in files] == [built_id]
    assert extra_id not in [row["id"] for row in files]
    channel = admin.post(
        f"{PREFIX}/projects/{project_id}/channels/web/x64/stable",
        json={
            "release_version": release["version"],
            "artifact_ids": [extra_id],
            "compatibility": {},
            "expected_sequence": 0,
        },
    )
    assert channel.status_code == 409
    assert channel.json()["code"] == "ARTIFACT_MISMATCH"
    republish = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [extra_id]},
    )
    assert republish.status_code == 409
    assert republish.json()["code"] == "PRECONDITION_FAILED"


def test_promote_rejects_public_downgrade(app, m3):
    admin = m3["admin"]
    project_id = m3["project_id"]
    release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
    with write_transaction(app.state.sessions) as db:
        artifact = app.state.artifact_store.put(
            db,
            project_id,
            b"public",
            "web_bundle",
            visibility="public",
            release_id=release["id"],
            stage="final",
        )
    response = admin.post(
        f"{PREFIX}/projects/{project_id}/artifacts/{artifact.id}/promote",
        json={"visibility": "private"},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "PRECONDITION_FAILED"


def test_promote_dedupes_by_candidate(app, m3):
    admin = m3["admin"]
    project_id = m3["project_id"]
    release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
    with write_transaction(app.state.sessions) as db:
        first = app.state.artifact_store.put(
            db,
            project_id,
            b"same-bytes",
            "web_bundle",
            release_id=release["id"],
            stage="unsigned",
            candidate_sha="a" * 40,
        )
        second = app.state.artifact_store.put(
            db,
            project_id,
            b"same-bytes",
            "web_bundle",
            release_id=release["id"],
            stage="unsigned",
            candidate_sha="b" * 40,
        )
        first_id, second_id = first.id, second.id
    promoted_first = admin.post(
        f"{PREFIX}/projects/{project_id}/artifacts/{first_id}/promote",
        json={"visibility": "public"},
    )
    promoted_second = admin.post(
        f"{PREFIX}/projects/{project_id}/artifacts/{second_id}/promote",
        json={"visibility": "public"},
    )
    assert promoted_first.status_code == promoted_second.status_code == 200
    assert promoted_first.json()["data"]["candidate_sha"] == "a" * 40
    assert promoted_second.json()["data"]["candidate_sha"] == "b" * 40
    assert promoted_first.json()["data"]["id"] != promoted_second.json()["data"]["id"]
    again = admin.post(
        f"{PREFIX}/projects/{project_id}/artifacts/{first_id}/promote",
        json={"visibility": "public"},
    )
    assert again.json()["data"]["id"] == promoted_first.json()["data"]["id"]


def test_download_respects_published_artifact_set(app, m3, client):
    admin = m3["admin"]
    project_id = m3["project_id"]
    source_sha = "1" * 40
    bind_source(app, project_id, source_sha)
    release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
    with write_transaction(app.state.sessions) as db:
        selected = app.state.artifact_store.put(
            db,
            project_id,
            b"selected",
            "web_bundle",
            visibility="public",
            release_id=release["id"],
            stage="final",
            candidate_sha=source_sha,
        )
        unselected = app.state.artifact_store.put(
            db,
            project_id,
            b"unselected",
            "language_pack",
            visibility="public",
            release_id=release["id"],
            stage="final",
            candidate_sha=source_sha,
        )
        selected_id, unselected_id = selected.id, unselected.id
    published = admin.post(
        f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
        json={"artifact_ids": [selected_id]},
    )
    assert published.status_code == 200, published.text
    assert client.get(f"/downloads/{selected_id}/bundle").status_code == 200
    assert client.get(f"/downloads/{unselected_id}/bundle").status_code == 404
    with write_transaction(app.state.sessions) as db:
        feed = app.state.artifact_store.put(
            db,
            project_id,
            b"feed",
            "update_feed",
            visibility="public",
            release_id=release["id"],
            stage="final",
        )
        feed_id = feed.id
    assert client.get(f"/downloads/{feed_id}/bundle").status_code == 200


class BoundedReader:
    def __init__(self, data):
        self.data = data
        self.offset = 0
        self.sizes = []

    def read(self, size=-1):
        assert size is not None and size > 0
        self.sizes.append(size)
        chunk = self.data[self.offset : self.offset + size]
        self.offset += len(chunk)
        return chunk


def test_artifact_store_streams_bounded_reads(app, m3):
    payload = b"x" * (3 * 1024 * 1024 + 7)
    reader = BoundedReader(payload)
    with write_transaction(app.state.sessions) as db:
        row = app.state.artifact_store.put_stream(db, m3["project_id"], reader, "web_bundle")
    assert row.size == len(payload)
    assert max(reader.sizes) <= 1024 * 1024
    assert app.state.artifact_store.read(row) == payload
    assert app.state.artifact_store.verify(row) == app.state.artifact_store.path_for(row)


def test_promote_does_not_load_artifact_bytes(app, m3, monkeypatch):
    admin = m3["admin"]
    project_id = m3["project_id"]
    release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
    with write_transaction(app.state.sessions) as db:
        unsigned = app.state.artifact_store.put(
            db,
            project_id,
            b"stream-me",
            "web_bundle",
            release_id=release["id"],
            stage="unsigned",
        )
        artifact_id = unsigned.id

    def fail(artifact):
        raise AssertionError("promote must not buffer the whole artifact")

    monkeypatch.setattr(app.state.artifact_store, "read", fail)

    def fail_stream(*args, **kwargs):
        raise AssertionError("promote must reuse the verified blob")

    monkeypatch.setattr(app.state.artifact_store, "put_stream", fail_stream)
    promoted = admin.post(
        f"{PREFIX}/projects/{project_id}/artifacts/{artifact_id}/promote",
        json={"visibility": "public"},
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["data"]["stage"] == "final"


def test_public_release_lists_are_capped(app, m3, client):
    app.state.settings.public_page_default_limit = 1
    app.state.settings.public_history_page_max_limit = 10
    for _ in range(12):
        make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled = True
        project.page_visibility = "public"
    url = "/api/public/v1/projects/t3code"
    project_page = client.get(url)
    assert project_page.status_code == 200, project_page.text
    current = project_page.json()["data"]["current_releases"]
    assert len(current) == 1
    cursor = project_page.json()["meta"]["next_cursor"]
    listing = client.get(f"{url}/releases", params={"cursor": cursor})
    assert listing.status_code == 200, listing.text
    assert len(listing.json()["data"]) == 10
    tail = client.get(f"{url}/releases", params={"cursor": listing.json()["meta"]["next_cursor"]})
    assert tail.status_code == 200, tail.text
    assert len(tail.json()["data"]) == 1
    assert tail.json()["meta"].get("next_cursor") is None
    versions = {
        release["version"] for release in current + listing.json()["data"] + tail.json()["data"]
    }
    assert len(versions) == 12
    assert client.get(f"{url}/releases", params={"limit": 50, "cursor": cursor}).status_code == 422
    assert client.get(f"{url}/releases?limit=0").status_code == 422


def test_release_pagination_reaches_all_versions(app, m3, client):
    from urllib.parse import quote

    for _ in range(3):
        make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled = True
        project.page_visibility = "public"
    page = client.get("/api/public/v1/projects/t3code?limit=1")
    assert page.status_code == 200
    assert page.json()["meta"]["next_cursor"]

    seen, cursor = [], None
    for _ in range(10):
        url = "/api/public/v1/projects/t3code/releases?limit=1"
        if cursor:
            url += f"&cursor={quote(cursor)}"
        response = client.get(url)
        assert response.status_code == 200, response.text
        payload = response.json()
        seen.extend(row["version"] for row in payload["data"])
        cursor = payload["meta"].get("next_cursor")
        if not cursor:
            break
    assert len(seen) == 3 and len(set(seen)) == 3

    first = m3["admin"].get(f"{PREFIX}/projects/{m3['project_id']}/releases?limit=1")
    assert first.status_code == 200
    assert len(first.json()["data"]) == 1
    cursor = first.json()["meta"]["next_cursor"]
    assert cursor
    second = m3["admin"].get(
        f"{PREFIX}/projects/{m3['project_id']}/releases?limit=1&cursor={quote(cursor)}"
    )
    assert second.status_code == 200
    assert len(second.json()["data"]) == 1
    assert second.json()["data"][0]["version"] != first.json()["data"][0]["version"]
    assert client.get("/api/public/v1/projects/t3code/releases?cursor=bad").status_code == 422


def test_release_cursor_rejects_non_ascii_and_out_of_range(app, m3, client):
    make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, m3["project_id"])
        project.enabled = True
        project.page_visibility = "public"
    url = "/api/public/v1/projects/t3code/releases"
    identity = "00000000-0000-0000-0000-000000000000"
    for cursor in (
        f"١٢٣:{identity}",
        f"99999999999999999999:{identity}",
        f"9223372036854775808:{identity}",
        "1:not-a-uuid",
        "1:",
    ):
        response = client.get(url, params={"cursor": cursor})
        assert response.status_code == 422, (cursor, response.text)
        assert response.json()["code"] == "CONFIG_INVALID"


def test_publish_retention_archives_old_releases(app, m3, client):
    admin, project_id = m3["admin"], m3["project_id"]
    app.state.settings.release_retention_count = 1
    source_sha = "b" * 40
    bind_source(app, project_id, source_sha)
    base = int(time.time()) - 300
    created = []
    for index in range(3):
        release = admin.post(f"{PREFIX}/projects/{project_id}/releases").json()["data"]
        with write_transaction(app.state.sessions) as db:
            row = db.get(Release, release["id"])
            row.created_at = base + index
            artifact = app.state.artifact_store.put(
                db,
                project_id,
                f"payload-{index}".encode(),
                "web_bundle",
                visibility="public",
                release_id=release["id"],
                stage="final",
                candidate_sha=source_sha,
            )
            artifact_id = artifact.id
        published = admin.post(
            f"{PREFIX}/projects/{project_id}/releases/{release['version']}/publish",
            json={"artifact_ids": [artifact_id], "source_sha": source_sha},
        )
        assert published.status_code == 200, published.text
        created.append((release["version"], release["id"], artifact_id))

    with app.state.sessions() as db:
        states = {row.version: row.state for row in db.scalars(select(Release))}
        remaining_releases = {row.release_id for row in db.scalars(select(Artifact))}
    assert states[created[0][0]] == "ARCHIVED"
    assert states[created[1][0]] == "ARCHIVED"
    assert states[created[2][0]] == "PUBLISHED"
    assert created[0][1] not in remaining_releases
    assert created[1][1] not in remaining_releases
    assert created[2][1] in remaining_releases
    assert client.get(f"/downloads/{created[0][2]}/bundle").status_code == 404
    assert client.get(f"/downloads/{created[2][2]}/bundle").status_code == 200


def test_retention_never_archives_protected_release(app, m3):
    project_id = m3["project_id"]
    created_at = int(time.time())
    created = []
    for index in range(2):
        with write_transaction(app.state.sessions) as db:
            release = versioning.reserve(db, project_id)
            release.state = "PUBLISHED"
            release.source_sha = "d" * 40
            release.created_at = created_at
            artifact = app.state.artifact_store.put(
                db,
                project_id,
                f"tie-{index}".encode(),
                "web_bundle",
                visibility="public",
                release_id=release.id,
                stage="final",
                candidate_sha="d" * 40,
            )
            created.append((release.id, artifact.id))
    # With equal created_at the row with the lower id sorts last and would be
    # the retention candidate; protecting it must leave both releases intact.
    protected_id = min(created[0][0], created[1][0])
    with write_transaction(app.state.sessions) as db:
        assert retention.enforce(db, project_id, 1, protect={protected_id}) == []
    with app.state.sessions() as db:
        assert db.get(Release, protected_id).state == "PUBLISHED"
        artifact_id = created[0][1] if created[0][0] == protected_id else created[1][1]
        assert db.get(Artifact, artifact_id) is not None


def test_retention_orders_by_published_at(app, m3):
    project_id = m3["project_id"]
    created_at = int(time.time()) - 100
    created = []
    for index, published_at in enumerate((created_at + 50, created_at + 10)):
        with write_transaction(app.state.sessions) as db:
            release = versioning.reserve(db, project_id)
            release.state = "PUBLISHED"
            release.source_sha = "e" * 40
            release.created_at = created_at
            release.published_at = published_at
            artifact = app.state.artifact_store.put(
                db,
                project_id,
                f"published-{index}".encode(),
                "web_bundle",
                visibility="public",
                release_id=release.id,
                stage="final",
                candidate_sha="e" * 40,
            )
            created.append((release.id, release.version, artifact.id))
    with write_transaction(app.state.sessions) as db:
        assert retention.enforce(db, project_id, 1) == [created[1][1]]
    with app.state.sessions() as db:
        assert db.get(Release, created[0][0]).state == "PUBLISHED"
        assert db.get(Release, created[1][0]).state == "ARCHIVED"


def test_retention_waits_for_started_download(app, m3):
    project_id = m3["project_id"]
    base = int(time.time()) - 100
    created = []
    for index in range(2):
        with write_transaction(app.state.sessions) as db:
            release = versioning.reserve(db, project_id)
            release.state = "PUBLISHED"
            release.source_sha = "f" * 40
            release.published_at = base + index
            artifact = app.state.artifact_store.put(
                db,
                project_id,
                f"download-{index}".encode(),
                "web_bundle",
                visibility="public",
                release_id=release.id,
                stage="final",
                candidate_sha="f" * 40,
            )
            created.append((release.id, release.version, artifact.id))
    with write_transaction(app.state.sessions) as db:
        db.add(
            DownloadEvent(
                artifact_id=created[0][2],
                source="platform",
                bytes=0,
                outcome="started",
                created_at=int(time.time()),
            )
        )
        assert retention.enforce(db, project_id, 1) == []
    with app.state.sessions() as db:
        assert db.get(Release, created[0][0]).state == "PUBLISHED"
        assert db.get(Artifact, created[0][2]) is not None
    with write_transaction(app.state.sessions) as db:
        event = db.scalar(select(DownloadEvent).where(DownloadEvent.artifact_id == created[0][2]))
        event.outcome = "full"
        assert retention.enforce(db, project_id, 1) == [created[0][1]]
    with app.state.sessions() as db:
        assert db.get(Release, created[0][0]).state == "ARCHIVED"
        assert db.get(Artifact, created[0][2]) is None


def test_download_start_event_protects_against_retention(app, m3, client):
    project_id = m3["project_id"]
    base = int(time.time()) - 100
    created = []
    for index in range(2):
        with write_transaction(app.state.sessions) as db:
            release = versioning.reserve(db, project_id)
            release.state = "PUBLISHED"
            release.source_sha = "1" * 40
            release.published_at = base + index
            artifact = app.state.artifact_store.put(
                db,
                project_id,
                f"race-{index}".encode(),
                "web_bundle",
                visibility="public",
                release_id=release.id,
                stage="final",
                candidate_sha="1" * 40,
            )
            created.append((release.id, artifact.id))
    store = app.state.artifact_store
    original = store.open_verified
    calls = []

    def wrapped(artifact):
        with write_transaction(app.state.sessions) as db:
            calls.append(retention.enforce(db, project_id, 1))
        return original(artifact)

    store.open_verified = wrapped
    try:
        response = client.get(f"/downloads/{created[0][1]}/bundle")
    finally:
        store.open_verified = original
    assert response.status_code == 200
    assert calls == [[]]
    with app.state.sessions() as db:
        assert db.get(Release, created[0][0]).state == "PUBLISHED"
        assert db.get(Artifact, created[0][1]) is not None
        event = db.scalar(select(DownloadEvent).where(DownloadEvent.artifact_id == created[0][1]))
        assert event.outcome == "full"


def test_publish_backfills_legacy_head_before_overwrite(app, m3):
    project_id = m3["project_id"]
    base = int(time.time()) - 100
    created = []
    for index in range(2):
        with write_transaction(app.state.sessions) as db:
            release = versioning.reserve(db, project_id)
            release.state = "PUBLISHED"
            release.source_sha = "2" * 40
            release.published_at = base + index
            artifact = app.state.artifact_store.put(
                db,
                project_id,
                f"legacy-{index}".encode(),
                "web_bundle",
                visibility="public",
                release_id=release.id,
                stage="final",
                candidate_sha="2" * 40,
            )
            created.append((release.version, release.id, artifact.id))
    now = int(time.time())
    legacy_manifest = {
        "schema_version": 1,
        "signed": {
            "sequence": 1,
            "expires_at": now + 3600,
            "artifacts": [{"id": created[0][2]}],
        },
        "signatures": [],
    }
    with write_transaction(app.state.sessions) as db:
        db.add(
            ChannelHead(
                project_id=project_id,
                platform="web",
                arch="x64",
                channel="stable",
                sequence=1,
                manifest_digest="sha256:" + "0" * 64,
                manifest_json=legacy_manifest,
                row_version=1,
                updated_at=now,
            )
        )
        artifact = db.get(Artifact, created[1][2])
        app.state.releases.publish_channel(
            db,
            project_id,
            "web",
            "x64",
            "stable",
            created[1][0],
            [artifact],
            {"pack_schema": 1},
            1,
        )
    with app.state.sessions() as db:
        legacy = db.scalar(
            select(ChannelManifest).where(
                ChannelManifest.project_id == project_id,
                ChannelManifest.sequence == 1,
            )
        )
        assert legacy is not None
        assert legacy.manifest_digest == "sha256:" + "0" * 64
    with write_transaction(app.state.sessions) as db:
        assert retention.enforce(db, project_id, 1) == [created[0][0]]
    with app.state.sessions() as db:
        assert db.get(Release, created[0][1]).state == "ARCHIVED"
        assert db.get(Artifact, created[0][2]) is None
        assert db.scalar(select(ChannelManifest).where(ChannelManifest.sequence == 1)) is None


def test_retention_keeps_channel_referenced_release_until_expiry(app, m3, client, monkeypatch):
    project_id = m3["project_id"]
    base = int(time.time()) - 300
    created = []
    for index in range(2):
        with write_transaction(app.state.sessions) as db:
            release = versioning.reserve(db, project_id)
            release.state = "PUBLISHED"
            release.source_sha = "c" * 40
            release.created_at = base + index
            artifact = app.state.artifact_store.put(
                db,
                project_id,
                f"channel-{index}".encode(),
                "web_bundle",
                visibility="public",
                release_id=release.id,
                stage="final",
                candidate_sha="c" * 40,
            )
            created.append((release.id, release.version, artifact.id))

    with write_transaction(app.state.sessions) as db:
        artifact = db.get(Artifact, created[0][2])
        app.state.releases.publish_channel(
            db,
            project_id,
            "web",
            "x64",
            "stable",
            created[0][1],
            [artifact],
            {"pack_schema": 1},
            0,
        )
        assert retention.enforce(db, project_id, 1) == []
    with app.state.sessions() as db:
        assert db.get(Release, created[0][0]).state == "PUBLISHED"
        assert db.get(Artifact, created[0][2]) is not None

    with write_transaction(app.state.sessions) as db:
        artifact = db.get(Artifact, created[1][2])
        app.state.releases.publish_channel(
            db,
            project_id,
            "web",
            "x64",
            "stable",
            created[1][1],
            [artifact],
            {"pack_schema": 1},
            1,
        )
    store = app.state.artifact_store
    sessions = app.state.sessions
    with sessions() as db:
        historical = db.scalar(select(ChannelManifest).where(ChannelManifest.sequence == 1))
        expires_at = historical.manifest_json["signed"]["expires_at"]
        blob = store.path_for(db.get(Artifact, created[0][2]))
    monkeypatch.setattr(retention, "time", Mock(time=lambda: expires_at - 1))
    dry = prune(store, sessions, retention_count=1, older_than_seconds=0)
    assert dry["orphan_files"] == 0
    applied = prune(store, sessions, retention_count=1, older_than_seconds=0, apply=True)
    assert applied["deleted_files"] == 0
    with sessions() as db:
        assert db.get(Release, created[0][0]).state == "PUBLISHED"
        assert db.get(Artifact, created[0][2]) is not None
        assert db.get(ChannelManifest, historical.id) is not None
    download = client.get(f"/downloads/{created[0][2]}/bundle")
    assert download.status_code == 200 and download.content == b"channel-0"
    assert blob.is_file()

    monkeypatch.setattr(retention, "time", Mock(time=lambda: expires_at))
    dry = prune(store, sessions, retention_count=1, older_than_seconds=0)
    assert dry["orphan_files"] == 1
    with sessions() as db:
        assert db.get(Release, created[0][0]).state == "PUBLISHED"
    applied = prune(store, sessions, retention_count=1, older_than_seconds=0, apply=True)
    assert applied["deleted_files"] == 1
    assert not blob.exists()
    with sessions() as db:
        assert db.get(Release, created[0][0]).state == "ARCHIVED"
        assert db.get(Artifact, created[0][2]) is None
        assert db.get(ChannelManifest, historical.id) is None


@pytest.mark.parametrize("mode", ["automatic", "manual"])
def test_scheduled_windows_publication_delivers_website_download_only(app, m3, client, mode):
    admin, project_id = m3["admin"], m3["project_id"]
    policy = admin.post(
        f"{PREFIX}/projects/{project_id}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"release_publish_mode": mode}},
    )
    assert policy.status_code == 201, policy.text
    now = int(time.time())
    uid = new_id()
    exe = b"exact verified Windows fixture"
    candidate, upstream = "b" * 40, "a" * 40
    dispatch = {"workflow_sha": "d" * 40, "dispatch_id": "e" * 32}
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.enabled = True
        release = versioning.reserve(db, project_id)
        release.release_lock = {"delivery_intent": "windows_website"}
        db.add(
            RepositoryBinding(
                project_id=project_id,
                github_repo_id=999,
                owner="fixture",
                name="mirror",
                url="https://github.com/fixture/mirror",
                verified_refs={"refs/heads/main": upstream},
                head_sha=None,
            )
        )
        version = release.version
        job = app.state.build_service.create(
            db, project_id, version, "windows", "x64", candidate, "sha256:" + "c" * 64, "installer"
        )
        artifact = app.state.artifact_store.put(
            db,
            project_id,
            exe,
            "installer",
            stage="unsigned",
            release_id=release.id,
            candidate_sha=candidate,
        )
        artifact_id = artifact.id
        job.state = "VERIFIED"
        entries = [
            {
                "artifact_id": artifact_id,
                "logical_name": f"T3-Code-{version}-x64.exe",
                "sha256": artifact.sha256,
                "size": artifact.size,
            }
        ]
        job.result_json = {
            "actions": {"candidate_sha": candidate, "actions_run_id": 55, **dispatch},
            "artifacts": entries,
        }
        db.add(
            Run(
                id=uid,
                project_id=project_id,
                state="RUNNING",
                lease_token=1,
                lease_expires_at=now + 350,
                created_at=now,
                updated_at=now,
                spec={
                    "source_head": upstream,
                    "candidate_destination": ["test"],
                    "windows_build": {
                        "job_id": job.id,
                        "version": version,
                        "submitted": {"candidate_sha": candidate, "dispatch_plan": dispatch},
                    },
                },
            )
        )
        db.flush()
        db.add(
            RunStep(
                run_id=uid,
                project_id=project_id,
                name="WINDOWS_BUILD",
                position=5,
                state="SUCCEEDED",
                result={"job_id": job.id, "state": "VERIFIED", "artifacts": entries},
                created_at=now,
                updated_at=now,
            )
        )
    app.state.runs.candidate_delivery = Mock()
    endpoint = f"{PREFIX}/projects/{project_id}"
    download = f"/downloads/{artifact_id}/T3-Code-{version}-x64.exe"
    assert client.get(download).status_code == 404
    promotion = admin.post(
        f"{endpoint}/artifacts/{artifact_id}/promote", json={"visibility": "public"}
    )
    assert promotion.status_code == 409, promotion.text
    publication = admin.post(
        f"{endpoint}/releases/{version}/publish",
        json={"artifact_ids": [artifact_id], "source_sha": candidate},
    )
    assert publication.status_code == 409, publication.text
    assert client.get(download).status_code == 404
    if mode == "automatic":
        with pytest.raises(DomainError) as caught:
            app.state.runs._publish_windows(uid, 1)
        assert caught.value.code == "CONFIG_BLOCKED"
    response = admin.patch(
        endpoint, headers={"If-Match": '"1"'}, json={"page_visibility": "public"}
    )
    assert response.status_code == 200, response.text
    published = app.state.runs._publish_windows(uid, 1)
    if mode == "manual":
        assert published["state"] == "AWAITING_APPROVAL"
        assert client.get(download).status_code == 404
        response = admin.post(
            f"{endpoint}/releases/{version}/publish", json={"artifact_ids": [artifact_id]}
        )
        assert response.status_code == 200, response.text
    assert app.state.runs._publish_windows(uid, 1)["state"] == "PUBLISHED"
    with app.state.sessions() as db:
        published = versioning.require(db, project_id, version)
        assert published.release_lock["windows_build_provenance"] == {
            "candidate_sha": candidate,
            "actions_run_id": 55,
            **dispatch,
        }
    page = client.get(f"{PUBLIC}/projects/t3code").json()["data"]
    (published_release,) = page["current_releases"]
    assert published_release["source_sha"] == upstream
    (file,) = published_release["files"]
    assert (file["url"], file["sha256"]) == (download, hashlib.sha256(exe).hexdigest())
    response = client.get(file["url"])
    assert response.content == exe
    assert response.headers["cache-control"] == "no-store"
    etag = response.headers["etag"]
    conditional = client.get(download, headers={"If-None-Match": etag})
    assert conditional.status_code == 304 and conditional.headers["cache-control"] == "no-store"
    partial = client.get(download, headers={"Range": "bytes=0-1"})
    assert partial.status_code == 206 and partial.headers["cache-control"] == "no-store"
    head = client.head(download)
    assert head.status_code == 200 and head.headers["cache-control"] == "no-store"
    assert (
        response.headers["content-disposition"]
        == f'attachment; filename="T3-Code-{version}-x64.exe"'
    )
    assert (
        client.get(f"{PUBLIC}/projects/t3code/channels/windows/x64/stable.json").status_code == 404
    )
    assert client.get(f"{PUBLIC}/projects/t3code/updates/windows/latest.yml").status_code == 404
    response = admin.patch(
        endpoint, headers={"If-Match": '"2"'}, json={"page_visibility": "private"}
    )
    assert response.status_code == 200, response.text
    assert client.get(download).status_code == 404
    assert client.get(download, headers={"If-None-Match": etag}).status_code == 404


def test_release_serial_uses_configured_platform_series(app, m3, monkeypatch):
    project_id = m3["project_id"]
    web_rules = RELEASE.platforms["web"].model_copy(update={"version_series": "2.5"})
    monkeypatch.setitem(RELEASE.platforms, "web", web_rules)
    with write_transaction(app.state.sessions) as db:
        assert versioning.reserve(db, project_id, "web").version == "2.5.1"
        assert versioning.reserve(db, project_id, "web").version == "2.5.2"
        assert versioning.reserve(db, project_id, "android").version == "1.0.1"


def test_publish_channel_rejects_invalid_arch_before_signing(app, m3):
    admin = m3["admin"]
    project_id = m3["project_id"]
    first = admin.post(f"{PREFIX}/projects/{project_id}/releases")
    assert first.status_code == 201
    version = first.json()["data"]["version"]
    with write_transaction(app.state.sessions) as db:
        release = db.scalar(select(Release).where(Release.project_id == project_id))
        release.state = "PUBLISHED"
        artifact_id = app.state.artifact_store.put(
            db,
            project_id,
            b"bundle",
            "web_bundle",
            visibility="public",
            release_id=release.id,
        ).id
    response = admin.post(
        f"{PREFIX}/projects/{project_id}/channels/web/x64.extra/stable",
        json={"release_version": version, "artifact_ids": [artifact_id]},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "CONFIG_INVALID"
