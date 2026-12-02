import time

import pytest
from argon2 import extract_parameters
from conftest import BOOTSTRAP, PASSWORD
from sqlalchemy import MetaData, UniqueConstraint, select

from l10n_platform.release import versioning
from l10n_platform.storage.models import (
    Account,
    Admin,
    BuildJob,
    Credential,
    Deployment,
    LoginThrottle,
    Provider,
    ResourceHealth,
    Run,
    RunStep,
    UsageEvent,
)
from l10n_platform.storage.transactions import write_transaction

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


def test_account_pagination_keeps_same_label_accounts_across_pages(app, admin):
    label = '共享 & "账号"'
    with write_transaction(app.state.sessions) as db:
        accounts = []
        for i in range(2):
            provider = Provider(
                name=f"provider-{i}",
                protocol="openai_chat",
                endpoint="https://example.invalid/v1",
                created_at=1,
            )
            db.add(provider)
            db.flush()
            account = Account(
                provider_id=provider.id, label=label, quota_group="group", created_at=1
            )
            db.add(account)
            db.flush()
            accounts.append(account.id)
        expected = sorted(accounts)

    settings = app.state.settings
    settings.api_default_page_limit = 10
    settings.api_max_page_limit = 1
    url = f"{PREFIX}/accounts"
    first = admin.get(url, params={"limit": 1})
    assert first.status_code == 200, first.text
    assert [account["id"] for account in first.json()["data"]] == expected[:1]
    cursor = first.json()["meta"]["next_cursor"]
    second = admin.get(url, params={"cursor": cursor})
    assert second.status_code == 200, second.text
    assert [account["id"] for account in second.json()["data"]] == expected[1:]
    assert second.json()["meta"].get("next_cursor") is None
    for params in ({"limit": 2}, {"cursor": "malformed"}):
        response = admin.get(url, params=params)
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "CONFIG_INVALID"


def test_health_pagination_keeps_tied_rows_in_descending_order(app, admin):
    with write_transaction(app.state.sessions) as db:
        db.add_all(
            ResourceHealth(resource_key=key, scope_type="account", scope_id=key, updated_at=1)
            for key in ("a", "b")
        )
    url = f"{PREFIX}/resource-health"
    first = admin.get(url, params={"limit": 1})
    assert first.status_code == 200, first.text
    assert [row["resource_key"] for row in first.json()["data"]] == ["b"]
    second = admin.get(url, params={"cursor": first.json()["meta"]["next_cursor"]})
    assert second.status_code == 200, second.text
    assert [row["resource_key"] for row in second.json()["data"]] == ["a"]
    assert second.json()["meta"].get("next_cursor") is None


def test_admin_projects_overview_and_releases_honor_low_page_max(app, admin, project):
    app.state.settings.api_max_page_limit = 1
    project_id = project["project_id"]
    with write_transaction(app.state.sessions) as db:
        for _ in range(2):
            versioning.reserve(db, project_id)
    for path in ("/projects", "/projects/overview"):
        response = admin.get(f"{PREFIX}{path}")
        assert response.status_code == 200, response.text
        assert len(response.json()["data"]) == 1
    url = f"{PREFIX}/projects/{project_id}/releases"
    first = admin.get(url)
    assert first.status_code == 200, first.text
    second = admin.get(url, params={"cursor": first.json()["meta"]["next_cursor"]})
    assert second.status_code == 200, second.text
    assert len(first.json()["data"]) == len(second.json()["data"]) == 1
    assert first.json()["data"][0]["id"] != second.json()["data"][0]["id"]
    assert second.json()["meta"].get("next_cursor") is None


def test_run_statistics_use_server_page_size_and_next_offset(app, admin, project):
    app.state.settings.api_max_page_limit = 10
    pid = project["project_id"]
    with write_transaction(app.state.sessions) as db:
        for i in range(12):
            run = Run(project_id=pid, created_at=i, updated_at=i)
            db.add(run)
            db.flush()
            db.add(
                RunStep(
                    project_id=pid,
                    run_id=run.id,
                    name="TRANSLATE",
                    position=1,
                    state="SUCCEEDED",
                    result={
                        "reuse_units": i,
                        "estimated_saved_input_tokens": 0,
                        "estimated_saved_output_tokens": 0,
                    },
                    created_at=i,
                    updated_at=i,
                )
            )
            db.add(
                UsageEvent(
                    request_id=f"fixture-{i}",
                    project_id=pid,
                    model_id=f"model-{i:02}",
                    usage_status="REAL",
                    created_at=i,
                )
            )

    for route, query, field, ordered in (
        (
            "usage/breakdown",
            {"group_by": "model"},
            "model_id",
            [f"model-{i:02}" for i in range(12)],
        ),
        ("reuse", {}, "reuse_units", list(reversed(range(12)))),
    ):
        url = f"{PREFIX}/stats/{route}"
        params = {"project_id": pid, **query}
        first = admin.get(url, params={**params, "offset": 0})
        assert first.status_code == 200, first.text
        data = first.json()
        assert [row[field] for row in data["data"]] == ordered[:10]
        assert data["meta"]["next_cursor"] == 10
        tail = admin.get(url, params={**params, "offset": data["meta"]["next_cursor"]})
        assert tail.status_code == 200, tail.text
        assert [row[field] for row in tail.json()["data"]] == ordered[10:]
        assert tail.json()["meta"].get("next_cursor") is None
        rejected = admin.get(url, params={**params, "limit": 21})
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["code"] == "CONFIG_INVALID"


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


def test_credentials_paginate_across_equal_priority_in_one_account(app, admin):
    app.state.vault.initialize(app.state.settings.master_key_file)
    with write_transaction(app.state.sessions) as db:
        provider = Provider(
            name="tie-test",
            protocol="openai_chat",
            endpoint="https://example.invalid",
            created_at=1,
        )
        db.add(provider)
        db.flush()
        account = Account(provider_id=provider.id, label="tie-test", quota_group="q", created_at=1)
        db.add(account)
        db.flush()
        account_id = account.id

    # Exercise ties in SQLite without changing the production priority constraint.
    metadata = MetaData()
    for table in (Account.__table__, Credential.__table__):
        table.to_metadata(metadata)
    from l10n_platform.storage.models import VaultSecret

    VaultSecret.__table__.to_metadata(metadata)
    credentials = metadata.tables["credentials"]
    credentials.constraints.difference_update(
        constraint
        for constraint in list(credentials.constraints)
        if isinstance(constraint, UniqueConstraint)
    )
    with app.state.engine.begin() as connection:
        Credential.__table__.drop(connection)
        credentials.create(connection)

    url = f"{PREFIX}/credentials"
    created = []
    for index in range(4):
        response = admin.post(
            url,
            json={
                "account_id": account_id,
                "priority": 5,
                "secret": f"fixture-key-{index}",
            },
        )
        assert response.status_code == 201, response.text
        created.append(response.json()["data"]["id"])

    cursor = None
    for expected in sorted(created):
        params = {"limit": 1, **({"cursor": cursor} if cursor else {})}
        response = admin.get(url, params=params)
        assert response.status_code == 200, response.text
        data = response.json()
        assert [item["id"] for item in data["data"]] == [expected]
        cursor = data["meta"].get("next_cursor")
        assert bool(cursor) == (expected != max(created))
    old_cursor = f'r1:["{account_id}",5]'
    assert admin.get(url, params={"cursor": old_cursor}).status_code == 422
