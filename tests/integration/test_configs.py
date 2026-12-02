from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from l10n_platform.storage.models import ConfigHead, ConfigRevision

PREFIX = "/api/admin/v1"


def create_revision(admin, project_id, content=None, revision=0, **headers):
    return admin.post(
        f"{PREFIX}/projects/{project_id}/configs/translation/revisions",
        json={"schema_version": 1, "content": content or {}},
        headers={"If-Match": f'"{revision}"', **headers},
    )


def test_cas_preserves_history(app, admin, project):
    app.state.settings.api_max_page_limit = 10
    pid = project["project_id"]
    first = create_revision(admin, pid)
    assert first.status_code == 201
    assert first.json()["data"]["revision"] == 1
    assert create_revision(admin, pid, {"max_items": 20}).status_code == 412
    second = create_revision(admin, pid, {"max_items": 20}, revision=1)
    assert second.status_code == 201
    response = admin.get(f"{PREFIX}/configs/translation/history", params={"project_id": pid})
    assert response.status_code == 200, response.text
    history = response.json()["data"]
    assert [r["revision"] for r in history] == [2, 1]
    assert history[1]["content"]["max_items"] == 40
    assert history[0]["content"]["max_items"] == 20
    assert history[0]["digest"] != history[1]["digest"]
    missing = admin.post(
        f"{PREFIX}/projects/{pid}/configs/translation/revisions",
        json={"schema_version": 1, "content": {}},
    )
    assert missing.status_code == 428


def test_project_and_global_isolation(admin, project, app):
    first = project["project_id"]
    second = admin.post(
        f"{PREFIX}/projects",
        json={
            "name": "Second",
            "slug": "second",
            "owner": "owner",
            "upstream_url": "https://github.com/example/second",
        },
    ).json()["data"]["project_id"]
    global_response = admin.post(
        f"{PREFIX}/configs/translation/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"max_items": 10}},
    )
    assert global_response.status_code == 201
    revision = create_revision(admin, first, {"max_items": 20}).json()["data"]
    eff1 = admin.get(f"{PREFIX}/projects/{first}/configs/effective").json()["data"]
    eff2 = admin.get(f"{PREFIX}/projects/{second}/configs/effective").json()["data"]
    assert eff1["translation"]["content"]["max_items"] == 20
    assert eff1["translation"]["source"] == "project"
    assert eff2["translation"]["content"]["max_items"] == 10
    assert eff2["translation"]["source"] == "global"
    # A head for project 2 must never point to project 1's revision, even via direct SQL.
    with app.state.sessions() as db:
        db.add(
            ConfigHead(
                scope=second,
                project_id=second,
                kind="translation",
                revision_id=revision["id"],
                row_version=1,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
    assert create_revision(admin, "missing-project").status_code == 404


@pytest.mark.parametrize(
    "content",
    [
        {"api_key": "secret-value"},
        {"max_items": 0},
        {"quality_attempts": 4},
        {"daily_budget": 10},
        {"max_items": "40"},
        {"arbitrary": {"password": "private-value"}},
    ],
)
def test_invalid_config_never_applies(admin, project, content):
    response = create_revision(admin, project["project_id"], content)
    assert response.status_code == 422
    assert "secret-value" not in response.text and "private-value" not in response.text
    head = admin.get(f"{PREFIX}/configs/export?kind=translation&project_id={project['project_id']}")
    assert head.json()["data"]["revision"] == 0


def test_config_idempotency_and_secret_free_export_import(admin, project):
    pid = project["project_id"]
    first = create_revision(admin, pid, **{"Idempotency-Key": "revision-key"})
    repeated = create_revision(admin, pid, **{"Idempotency-Key": "revision-key"})
    assert repeated.status_code == 201
    assert repeated.json()["data"]["id"] == first.json()["data"]["id"]
    assert (
        create_revision(
            admin,
            pid,
            {"max_items": 12},
            **{
                "Idempotency-Key": "revision-key",
            },
        ).status_code
        == 409
    )
    exported = admin.get(f"{PREFIX}/configs/export?kind=translation&project_id={pid}")
    assert exported.headers["etag"] == '"1"'
    data = exported.json()["data"]
    imported = admin.post(
        f"{PREFIX}/configs/import",
        headers={"If-Match": '"1"'},
        json={
            "kind": "translation",
            "schema_version": 1,
            "project_id": pid,
            "content": data["content"],
        },
    )
    assert imported.status_code == 201
    assert imported.json()["data"]["digest"] == data["digest"]
    assert imported.json()["data"]["revision"] == 2


def test_two_concurrent_cas_writers_one_winner(admin, project, app):
    pid = project["project_id"]
    cookies = dict(admin.cookies)
    headers = {"X-CSRF-Token": admin.headers["X-CSRF-Token"]}

    def submit(items):
        with TestClient(
            app, base_url="https://testserver", cookies=cookies, headers=headers
        ) as client:
            return create_revision(client, pid, {"max_items": items}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, [10, 20])) == [201, 412]
    with app.state.sessions() as db:
        assert len(list(db.scalars(select(ConfigRevision)))) == 1


def test_publish_policy_defaults_to_automatic_and_can_be_overridden_per_project(admin, project):
    base = f"{PREFIX}/configs/schedule/revisions"
    response = admin.post(
        base, headers={"If-Match": '"0"'}, json={"schema_version": 1, "content": {}}
    )
    assert response.status_code == 201, response.text
    assert response.json()["data"]["content"]["release_publish_mode"] == "automatic"
    project_url = f"{PREFIX}/projects/{project['project_id']}/configs"
    response = admin.post(
        f"{project_url}/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"release_publish_mode": "manual"}},
    )
    assert response.status_code == 201, response.text
    effective = admin.get(f"{project_url}/effective").json()["data"]
    assert effective["schedule"]["content"]["release_publish_mode"] == "manual"


def test_network_and_schedule_validation(admin):
    assert (
        admin.post(
            f"{PREFIX}/configs/validate",
            json={
                "kind": "schedule",
                "schema_version": 1,
                "content": {"lease_seconds": 60, "heartbeat_seconds": 30},
            },
        ).status_code
        == 422
    )
    assert (
        admin.post(
            f"{PREFIX}/configs/validate",
            json={
                "kind": "network",
                "schema_version": 1,
                "content": {
                    key: {"mode": "proxy_required", "profile_refs": []}
                    for key in ["github", "models", "build_deps"]
                },
            },
        ).status_code
        == 422
    )


def test_config_defaults_honor_policies_and_project_onboarding_locale(app, admin):
    from l10n_platform.policies import LOCALIZATION, RELEASE
    from l10n_platform.storage.models import Project
    from l10n_platform.storage.transactions import write_transaction

    global_resp = admin.get(f"{PREFIX}/configs/defaults")
    assert global_resp.status_code == 200
    global_data = global_resp.json()["data"]
    assert global_data["translation"]["locale"] == LOCALIZATION.default_locale
    assert global_data["schedule"]["discover_interval_seconds"] == (
        RELEASE.schedule.discover_interval_seconds
    )
    assert global_data["template"] == {
        "id": LOCALIZATION.default_template.id,
        "version": LOCALIZATION.default_template.version,
    }

    with write_transaction(app.state.sessions) as db:
        project = Project(
            slug="custom-locale-proj",
            name="Custom Locale",
            adapter_id="generic",
            upstream_url="https://github.com/owner/repo",
            owner="owner",
            repo_name="repo",
            platforms=["web"],
            onboarding={"locale": "fr-CA"},
            created_at=1,
        )
        db.add(project)
        db.flush()
        project_id = project.id

    proj_resp = admin.get(f"{PREFIX}/configs/defaults?project_id={project_id}")
    assert proj_resp.status_code == 200
    assert proj_resp.json()["data"]["translation"]["locale"] == "fr-CA"


@pytest.mark.parametrize(
    ("adapter", "onboarding_locale", "global_locale"),
    [("generic", "fr-CA", "zh-CN"), ("t3code", "zh-CN", "fr-CA")],
)
def test_project_locale_with_global_translation_revision(
    app, m2, adapter, onboarding_locale, global_locale
):
    from test_runs import bind

    from l10n_platform.storage.models import Project, Run
    from l10n_platform.storage.transactions import write_transaction

    admin, project_id = m2["admin"], m2["project_id"]
    bind(app, project_id, "a" * 40)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.adapter_id = adapter
        project.onboarding = {"locale": onboarding_locale, "catalogs": []}
    revision = admin.post(
        f"{PREFIX}/configs/translation/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"locale": global_locale, "max_items": 13}},
    )
    assert revision.status_code == 201, revision.text

    effective_url = f"{PREFIX}/projects/{project_id}/configs/effective"
    inherited = admin.get(effective_url).json()["data"]["translation"]
    assert inherited["source"] == "global"
    assert inherited["content"]["max_items"] == 13
    assert inherited["content"]["locale"] == onboarding_locale
    assert (
        admin.get(f"{PREFIX}/configs/effective").json()["data"]["translation"]["content"]["locale"]
        == global_locale
    )
    defaults = admin.get(f"{PREFIX}/configs/defaults", params={"project_id": project_id})
    assert defaults.json()["data"]["translation"]["locale"] == onboarding_locale
    assert app.state.translation_service._config(project_id)["locale"] == onboarding_locale

    response = admin.post(
        f"{PREFIX}/projects/{project_id}/runs", json={"pool_id": m2["pool"]["id"]}
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["id"]
    with app.state.sessions() as db:
        assert db.get(Run, run_id).spec["locale"] == onboarding_locale
    assert admin.post(f"{PREFIX}/runs/{run_id}/cancel").status_code == 200

    overridden = create_revision(admin, project_id, {"locale": global_locale})
    assert overridden.status_code == 201, overridden.text
    effective = admin.get(effective_url).json()["data"]["translation"]
    assert effective["source"] == "project"
    assert effective["content"]["locale"] == global_locale
    assert app.state.translation_service._config(project_id)["locale"] == global_locale
    response = admin.post(
        f"{PREFIX}/projects/{project_id}/runs", json={"pool_id": m2["pool"]["id"]}
    )
    if adapter == "t3code":
        assert response.status_code == 409, response.text
    else:
        assert response.status_code == 202, response.text
        with app.state.sessions() as db:
            assert db.get(Run, response.json()["data"]["id"]).spec["locale"] == global_locale
