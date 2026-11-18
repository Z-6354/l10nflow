from sqlalchemy import select

from l10n_platform.storage.models import NetworkProfile, NetworkProfileRevision, Project

PREFIX = "/api/admin/v1"


def test_project_cursor_pagination_reaches_all_205_records(admin, app):
    with app.state.sessions.begin() as db:
        db.add_all(
            Project(
                id=f"{index:036d}",
                slug=f"project-{index}",
                name=f"Project {index}",
                adapter_id="t3code",
                upstream_url="https://github.com/example/project",
                owner="owner",
                repo_name=f"repo-{index}",
                platforms=["web"],
                created_at=1,
            )
            for index in range(205)
        )
    cursor, identities = None, []
    while True:
        response = admin.get(
            f"{PREFIX}/projects?limit=50" + (f"&cursor={cursor}" if cursor else "")
        )
        assert response.status_code == 200
        body = response.json()
        identities.extend(row["id"] for row in body["data"])
        cursor = body["meta"]["next_cursor"]
        if not cursor:
            break
    assert len(identities) == len(set(identities)) == 205


def test_old_probe_result_cannot_mark_new_profile_revision_healthy(admin, app, m1):
    identity = m1["profile"]["id"]
    original = m1["fake"].handle
    revised = [False]

    def handle(request):
        if request.url.path == "/meta" and not revised[0]:
            revised[0] = True
            with app.state.sessions.begin() as db:
                row = db.get(NetworkProfile, identity)
                old = db.scalar(
                    select(NetworkProfileRevision).where(
                        NetworkProfileRevision.profile_id == identity,
                        NetworkProfileRevision.revision == 1,
                    )
                )
                row.head_revision, row.health, row.last_probe_at = 2, "UNTESTED", None
                db.add(
                    NetworkProfileRevision(
                        profile_id=identity,
                        revision=2,
                        content_json=old.content_json | {"endpoint": "http://127.0.0.1:2222"},
                        created_at=1,
                    )
                )
        return original(request)

    m1["fake"].handle = handle
    response = admin.post(f"{PREFIX}/network/profiles/{identity}/probe")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["state"] == "SUPERSEDED"
    with app.state.sessions() as db:
        assert db.get(NetworkProfile, identity).health == "UNTESTED"
