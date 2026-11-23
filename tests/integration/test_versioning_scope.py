from l10n_platform.release import versioning
from l10n_platform.storage.models import Release
from l10n_platform.storage.transactions import write_transaction


def test_platform_reservations_increment_independently(app, m2):
    project_id = m2["project_id"]
    with write_transaction(app.state.sessions) as db:
        windows = versioning.reserve(db, project_id, "windows")
        linux = versioning.reserve(db, project_id, "linux")
        db.add(
            Release(
                project_id=project_id,
                platform="windows",
                version="1.0.2",
                state="PUBLISHED",
                created_at=1,
            )
        )
        db.flush()
        assert windows.version == linux.version == "1.0.1"
        assert versioning.reserve(db, project_id, "windows").version == "1.0.3"
        assert versioning.reserve(db, project_id, "web").version == "1.0.1"
