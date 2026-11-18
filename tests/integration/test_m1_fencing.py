import inspect
import sqlite3

from sqlalchemy.engine import make_url

from l10n_platform.storage.models import Operation


def test_final_fence_holds_write_lock_before_reading_mutable_authority(admin, app, m1):
    """A concurrent revoke cannot commit between the final authorization read and success write."""
    service = app.state.project_service
    original = service.fence
    blocked = []
    path = make_url(app.state.settings.database_url).database

    def fenced(db, operation_id, token):
        result = original(db, operation_id, token)
        caller = inspect.currentframe().f_back.f_code.co_name
        if caller == "execute" and db.get(Operation, operation_id).phase == "REFS_VERIFYING":
            # This independent connection represents the revoke request's BEGIN IMMEDIATE.
            # With legacy Session.begin it succeeds here and exposes the stale-read window.
            with sqlite3.connect(path, timeout=0) as concurrent:
                try:
                    concurrent.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    assert "locked" in str(error)
                    blocked.append(True)
                else:
                    concurrent.rollback()
                    blocked.append(False)
        return result

    service.fence = fenced
    response = admin.post(
        f"/api/admin/v1/projects/{m1['project']['project_id']}/repository",
        json={"connection_id": m1["connection_id"]},
    )
    operation_id = response.json()["data"]["id"]
    service.step(operation_id)
    assert blocked == [True]
    with app.state.sessions() as db:
        assert db.get(Operation, operation_id).state == "SUCCEEDED"
