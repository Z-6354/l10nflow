import time

import pytest
from argon2 import extract_parameters
from sqlalchemy import select

from l10n_platform.release import versioning
from l10n_platform.storage.models import Admin, BuildJob, Deployment, LoginThrottle
from l10n_platform.storage.transactions import write_transaction
from tests.conftest import BOOTSTRAP, PASSWORD

PREFIX = "/api/admin/v1"


@pytest.mark.parametrize("collection", ["builds", "deployments"])
def test_project_lists_use_configured_cursor_pages(app, admin, project, collection):
    app.state.settings.api_default_page_limit = 1
    app.state.settings.api_max_page_limit = 2
    project_id = project["project_id"]
    with write_transaction(app.state.sessions) as db:
        release = versioning.reserve(db, project_id)
        artifact = app.state.artifact_store.put(
            db, project_id, b"bundle", "web_bundle", release_id=release.id
        )
        rows = []
        for _ in range(3):
            if collection == "builds":
                row = BuildJob(
                    project_id=project_id,
                    release_id=release.id,
                    platform="web",
                    arch="any",
                    candidate_sha="a" * 40,
                    toolchain_digest="sha256:" + "b" * 64,
                    created_at=1,
                    updated_at=1,
                )
            else:
                row = Deployment(
                    project_id=project_id,
                    release_id=release.id,
                    artifact_id=artifact.id,
                    target_ref="versions/test",
                    state="DEPLOYED",
                    receipt_digest="sha256:" + "c" * 64,
                    created_at=1,
                )
            rows.append(row)
        db.add_all(rows)
        db.flush()
        expected = sorted((row.id for row in rows), reverse=True)

    url = f"{PREFIX}/projects/{project_id}/{collection}"
    first = admin.get(url)
    assert first.status_code == 200, first.text
    assert [row["id"] for row in first.json()["data"]] == expected[:1]
    second = admin.get(url, params={"limit": 2, "cursor": first.json()["meta"]["next_cursor"]})
    assert second.status_code == 200, second.text
    assert [row["id"] for row in second.json()["data"]] == expected[1:]
    assert second.json()["meta"].get("next_cursor") is None
    assert admin.get(url, params={"limit": 3}).status_code == 422


def test_custom_auth_policy_reaches_setup_login_and_logout(app, client):
    settings = app.state.settings
    settings.session_cookie_name = "custom_session"
    settings.argon2_time_cost = 2
    settings.argon2_memory_cost = 8192
    settings.argon2_parallelism = 1
    settings.login_client_max_attempts = 1
    settings.login_throttle_window_seconds = 5

    setup = client.post(
        f"{PREFIX}/setup",
        json={"login": "admin", "password": PASSWORD, "bootstrap_token": BOOTSTRAP},
    )
    assert setup.status_code == 201, setup.text
    assert client.cookies.get("custom_session")
    assert client.get(f"{PREFIX}/session").status_code == 200
    with app.state.sessions() as db:
        params = extract_parameters(db.scalar(select(Admin.password_hash)))
        assert (params.time_cost, params.memory_cost, params.parallelism) == (2, 8192, 1)
    logout = client.delete(
        f"{PREFIX}/session", headers={"X-CSRF-Token": setup.json()["data"]["csrf_token"]}
    )
    assert logout.status_code == 204, logout.text
    assert client.cookies.get("custom_session") is None

    bad = {"login": "admin", "password": PASSWORD + "wrong"}
    assert client.post(f"{PREFIX}/sessions", json=bad).status_code == 401
    assert client.post(f"{PREFIX}/sessions", json=bad).status_code == 429
    with write_transaction(app.state.sessions) as db:
        for scope in db.scalars(select(LoginThrottle)):
            scope.window_start = int(time.time()) - 10
    assert (
        client.post(f"{PREFIX}/sessions", json={"login": "admin", "password": PASSWORD}).status_code
        == 201
    )
