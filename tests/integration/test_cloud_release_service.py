import hashlib
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr

from l10n_platform.adapters.storage.r2 import R2Client
from l10n_platform.application.cloud_release_service import CloudReleaseService
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import RELEASE
from l10n_platform.storage.models import Artifact, Project, Release, Run, RunStep, new_id
from l10n_platform.storage.transactions import write_transaction

COMMIT = "a" * 40
DATA = b"remote Windows installer"
KEY = "fixture/releases/windows.exe"


@pytest.fixture
def single_platform_candidate(app, m3):
    project_id = m3["project_id"]
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.enabled, project.page_visibility, project.platforms = True, "public", ["windows"]
        project.build_repository = {
            "installation_verified": True,
            "branch": f"projects/{project.slug}",
            "owner": "shared",
            "name": "builds",
            "repository_id": 203,
            "installation_id": 42,
        }
        slug = project.slug
        parent_id = new_id()
        db.add(
            Run(
                id=parent_id,
                project_id=project_id,
                kind="LOCALIZE",
                state="SUCCEEDED",
                phase="DONE",
                spec={"upstream_release_id": 1},
                created_by="scheduler",
                created_at=1,
                updated_at=1,
            )
        )
        db.flush()
        db.add(
            RunStep(
                run_id=parent_id,
                project_id=project_id,
                name="COMMIT",
                position=1,
                state="SUCCEEDED",
                result={"candidate_sha": COMMIT},
                attempts=1,
                created_at=1,
                updated_at=1,
            )
        )
        # The old run has a Linux build, but Linux is no longer enabled on the project.
        for platform in ("windows", "linux"):
            release_id, artifact_id, run_id = new_id(), new_id(), new_id()
            db.add(
                Release(
                    id=release_id,
                    project_id=project_id,
                    platform=platform,
                    version="1.0.1",
                    state="PUBLISHED",
                    release_lock={"artifact_ids": [artifact_id]},
                    created_at=1,
                    published_at=1,
                )
            )
            db.add(
                Run(
                    id=run_id,
                    project_id=project_id,
                    kind="LOCALIZE",
                    state="SUCCEEDED",
                    phase="DONE",
                    spec={"shared_run_id": parent_id, "scheduled_platform": platform},
                    created_by="scheduler",
                    created_at=1,
                    updated_at=1,
                )
            )
            db.flush()
            db.add(
                Artifact(
                    id=artifact_id,
                    project_id=project_id,
                    release_id=release_id,
                    kind="installer",
                    stage="final",
                    sha256=hashlib.sha256(DATA).hexdigest(),
                    size=len(DATA),
                    storage_ref=KEY,
                    storage_backend="r2",
                    storage_key=KEY,
                    visibility="public",
                    candidate_sha=COMMIT,
                    created_at=1,
                )
            )
            db.add(
                RunStep(
                    run_id=run_id,
                    project_id=project_id,
                    name="PUBLISH",
                    position=1,
                    state="SUCCEEDED",
                    result={"artifact_id": artifact_id},
                    attempts=1,
                    created_at=1,
                    updated_at=1,
                )
            )
    return project_id, parent_id, f"{slug}/v-l10nflow-000000000001-{parent_id}"


@pytest.mark.parametrize("payload", [DATA, b"X" + DATA[1:]], ids=["verified", "tampered"])
@pytest.mark.parametrize("configured_name", [False, True])
def test_single_platform_cloud_publish_reads_r2_only_artifact(
    app, single_platform_candidate, payload, configured_name, monkeypatch
):
    asset_name = RELEASE.platforms["windows"].cloud_asset
    if configured_name:
        asset_name = "desktop-installer.exe"
        policy = RELEASE.platforms["windows"].model_copy(update={"cloud_asset": asset_name})
        monkeypatch.setitem(RELEASE.platforms, "windows", policy)
    project_id, parent_id, tag = single_platform_candidate
    store, sessions = app.state.artifact_store, app.state.sessions
    with sessions() as db:
        parent, commit, artifacts = CloudReleaseService._latest_complete(db, project_id)
        assert parent.id == parent_id and commit == COMMIT
        assert artifacts.keys() == {"windows"}
        assert not store.path_for(artifacts["windows"]).exists()

    github = Mock()
    client = github.client.return_value
    client.get_repository.return_value = {"visibility": "public"}
    release = {"id": 1, "tag_name": tag, "draft": True}
    assets, uploads, reads = [], [], []
    tag_sha = None

    def api(method, path, *_args, body=None, **_kwargs):
        nonlocal tag_sha
        if method == "POST" and path.endswith("/git/refs"):
            tag_sha = body["sha"]
        elif method == "PATCH":
            release["draft"] = False
        elif method == "GET" and "/git/ref/tags/" in path:
            return (
                {"ref": f"refs/tags/{tag}", "object": {"type": "commit", "sha": tag_sha}}
                if tag_sha
                else None
            )
        elif method == "GET" and "/matching-refs/" in path:
            return []
        return release.copy()

    def upload(method, url, **kwargs):
        assert method == "POST" and url.endswith(f"?name={asset_name}")
        data = b"".join(kwargs["content"])
        uploads.append(data)
        row = {
            "name": asset_name,
            "state": "uploaded",
            "size": len(data),
            "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
        }
        assets.append(row)
        return httpx.Response(201, json=row)

    def object_storage(request):
        assert request.method == "GET"
        assert request.url == f"https://r2.example/bucket/{KEY}"
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        reads.append(request.url.path)
        return httpx.Response(200, stream=httpx.ByteStream(payload))

    client.json.side_effect = api
    client.pages.side_effect = lambda path, _token: assets if path.endswith("/assets") else []
    client.network.request.side_effect = upload
    settings = app.state.settings.model_copy(
        update={
            "r2_endpoint": "https://r2.example",
            "r2_bucket": "bucket",
            "r2_access_key_id": "test",
            "r2_secret_access_key": SecretStr("test"),
            "r2_public_base_url": "https://download.example",
        }
    )
    with httpx.Client(transport=httpx.MockTransport(object_storage)) as http:
        service = CloudReleaseService(
            sessions, settings, store, github, r2=R2Client(settings, http)
        )
        if payload == DATA:
            service._publish_latest(project_id, "shared/builds", 203, 42)
            assert uploads == [DATA]
            assert release["draft"] is False
        else:
            with pytest.raises(DomainError, match="ARTIFACT_MISMATCH"):
                service._publish_latest(project_id, "shared/builds", 203, 42)
            client.pages.assert_not_called()
            client.network.request.assert_not_called()
    assert reads == [f"/bucket/{KEY}"]
    with sessions() as db:
        assert (db.get(Run, parent_id).result or {}).get("cloud_release") == (
            tag if payload == DATA else None
        )


def test_cloud_publish_waits_for_all_enabled_platforms(app, single_platform_candidate):
    project_id, _, _ = single_platform_candidate
    with write_transaction(app.state.sessions) as db:
        db.get(Project, project_id).platforms = ["windows", "web"]
        db.flush()
        assert CloudReleaseService._latest_complete(db, project_id) is None
