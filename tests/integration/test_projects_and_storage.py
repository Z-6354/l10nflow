import sqlite3
import subprocess
import sys

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from l10n_platform.storage.db import SCHEMA_VERSION
from l10n_platform.storage.models import AuditEvent, ConfigHead, ConfigRevision

PREFIX = "/api/admin/v1"


def test_project_idempotency_and_safe_defaults(admin, app):
    body = {
        "name": "Example",
        "slug": "example",
        "owner": "owner",
        "upstream_url": "https://github.com/example/project",
    }
    headers = {"Idempotency-Key": "project-request"}
    first = admin.post(f"{PREFIX}/projects", json=body, headers=headers)
    second = admin.post(f"{PREFIX}/projects", json=body, headers=headers)
    assert first.status_code == second.status_code == 202
    assert first.json()["data"] == second.json()["data"]
    conflict = admin.post(f"{PREFIX}/projects", json={**body, "name": "Other"}, headers=headers)
    assert conflict.status_code == 409
    data = first.json()["data"]
    detail = admin.get(f"{PREFIX}/projects/{data['project_id']}").json()["data"]
    assert detail["repo_name"] == "example-localization"
    assert detail["enabled"] is False
    assert (
        detail["source_visibility"]
        == detail["artifact_visibility"]
        == detail["page_visibility"]
        == "private"
    )
    operation = admin.get(f"{PREFIX}/operations/{data['operation_id']}").json()["data"]
    assert operation["state"] == "PENDING"
    assert operation["code"] == "CAPABILITY_MISSING"
    assert (
        admin.patch(
            f"{PREFIX}/projects/{data['project_id']}",
            json={"enabled": True},
            headers={"If-Match": '"1"'},
        ).status_code
        == 409
    )
    with app.state.sessions() as db:
        assert (
            len(
                list(db.scalars(select(AuditEvent).where(AuditEvent.event == "PROJECT_REGISTERED")))
            )
            == 1
        )


def test_project_patch_cas_and_pagination(admin, project):
    pid = project["project_id"]
    path = f"{PREFIX}/projects/{pid}"
    assert (
        admin.patch(path, json={"name": "Renamed"}, headers={"If-Match": '"1"'}).status_code == 200
    )
    assert admin.patch(path, json={"name": "Stale"}, headers={"If-Match": '"1"'}).status_code == 412
    assert admin.get(f"{PREFIX}/projects?limit=201").status_code == 422
    assert admin.get(path).json()["data"]["name"] == "Renamed"


def test_database_scope_and_immutability(admin, project, app):
    pid = project["project_id"]
    revision = admin.post(
        f"{PREFIX}/projects/{pid}/configs/translation/revisions",
        json={"schema_version": 1, "content": {}},
        headers={"If-Match": '"0"'},
    ).json()["data"]
    with app.state.sessions() as db:
        with pytest.raises(IntegrityError):
            db.execute(
                update(ConfigRevision)
                .where(ConfigRevision.id == revision["id"])
                .values(content_json={"max_items": 1})
            )
            db.commit()
        db.rollback()
        with pytest.raises(IntegrityError):
            db.execute(text("DELETE FROM config_revisions WHERE id=:id"), {"id": revision["id"]})
            db.commit()
        db.rollback()
        db.add(
            ConfigHead(
                scope="global",
                project_id=pid,
                kind="translation",
                revision_id=revision["id"],
                row_version=1,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


def test_health_unknown_routes_and_oversized_body(client):
    assert client.get("/health/live").json()["status"] == "ok"
    assert client.get("/health/ready").json()["schema_version"] == SCHEMA_VERSION
    assert client.get(f"{PREFIX}/unknown").status_code == 404
    assert client.post(f"{PREFIX}/setup", content=b"x" * 262145).status_code == 413


def test_online_backup_and_refuse_overwrite(admin, app, tmp_path, monkeypatch):
    destination = tmp_path / "backup.sqlite"
    monkeypatch.setenv("L10NFLOW_DATABASE_URL", app.state.settings.database_url)
    result = subprocess.run(
        [sys.executable, "-m", "l10n_platform.cli", "backup", str(destination)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(destination) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT COUNT(*) FROM admins").fetchone()[0] == 1
    assert destination.stat().st_mode & 0o777 == 0o600
    repeated = subprocess.run(
        [sys.executable, "-m", "l10n_platform.cli", "backup", str(destination)], capture_output=True
    )
    assert repeated.returncode != 0
