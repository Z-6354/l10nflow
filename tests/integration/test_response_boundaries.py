from sqlalchemy import event
from sqlalchemy.exc import OperationalError

PREFIX = "/api/admin/v1"


def test_commit_failure_is_error_before_success_response(admin, app):
    def fail_commit(session):
        raise OperationalError("injected storage fault", {}, Exception("sensitive-storage-detail"))

    session_type = app.state.sessions.class_
    event.listen(session_type, "before_commit", fail_commit)
    try:
        response = admin.post(
            f"{PREFIX}/projects",
            json={
                "name": "Must rollback",
                "slug": "rollback",
                "owner": "owner",
                "upstream_url": "https://github.com/example/project",
            },
        )
    finally:
        event.remove(session_type, "before_commit", fail_commit)
    assert response.status_code == 503
    assert response.json()["code"] == "STORAGE_UNAVAILABLE"
    assert "sensitive-storage-detail" not in response.text
    assert admin.get(f"{PREFIX}/projects").json()["data"] == []


def test_raw_export_import_round_trip(admin, project):
    pid = project["project_id"]
    first = admin.post(
        f"{PREFIX}/projects/{pid}/configs/translation/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"max_items": 13}},
    )
    assert first.status_code == 201
    exported = admin.get(f"{PREFIX}/configs/export?kind=translation&project_id={pid}").json()[
        "data"
    ]
    imported = admin.post(f"{PREFIX}/configs/import", json=exported, headers={"If-Match": '"1"'})
    assert imported.status_code == 201
    assert imported.json()["data"]["revision"] == 2
    assert imported.json()["data"]["digest"] == exported["digest"]
    assert imported.json()["data"]["id"] != exported["id"]


def test_static_files_spa_and_symlink_escape(client, app, tmp_path):
    root = app.state.settings.web_dist
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text('<html lang="zh-CN"><body>L10nFlow</body></html>')
    (root / "assets/app.js").write_text('console.log("L10nFlow");')
    secret = tmp_path / "private.txt"
    secret.write_text("private-file-never-expose")
    (root / "assets/leak.txt").symlink_to(secret)
    assert "L10nFlow" in client.get("/admin").text
    assert client.get("/admin/projects").headers["cache-control"] == "no-cache"
    assert "javascript" in client.get("/assets/app.js").headers["content-type"]
    assert client.get("/assets/missing.js").status_code == 404
    escaped = client.get("/assets/leak.txt")
    assert escaped.status_code == 404 and "private-file-never-expose" not in escaped.text
    assert client.get(f"{PREFIX}/unknown").status_code == 404
    method = client.put(f"{PREFIX}/session")
    assert method.status_code == 405
    assert method.headers["content-type"] == "application/problem+json"
