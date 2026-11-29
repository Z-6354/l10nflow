import sqlite3
import threading

import pytest

from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.storage.db import SCHEMA_VERSION, restore_backup
from l10n_platform.storage.models import Project, ProjectSchedule
from l10n_platform.storage.transactions import write_transaction

PREFIX = "/api/admin/v1"


class FakeDiscoverer:
    def __init__(self, state="NO_CHANGE", error=None):
        self.calls = []
        self.state = state
        self.error = error

    def discover(self, project_id):
        self.calls.append(project_id)
        if self.error:
            raise self.error
        return {"state": self.state}


def enable(app, project_id):
    with write_transaction(app.state.sessions) as db:
        db.get(Project, project_id).enabled = True


def schedule(admin, enabled=True, expected=0):
    return admin.post(
        f"{PREFIX}/configs/schedule/revisions",
        headers={"If-Match": f'"{expected}"'},
        json={
            "schema_version": 1,
            "content": {"enabled": enabled, "discover_interval_seconds": 900},
        },
    )


def test_scheduler_respects_interval_and_disable(app, admin, project):
    enable(app, project["project_id"])
    assert schedule(admin).status_code == 201
    discoverer = FakeDiscoverer()
    service = Scheduler(app.state.sessions, app.state.settings, discoverer)
    assert service.tick(now=1000) == 1
    assert discoverer.calls == [project["project_id"]]
    assert service.tick(now=1000) == 0
    assert service.tick(now=1899) == 0
    assert service.tick(now=1901) == 1
    assert len(discoverer.calls) == 2
    with app.state.sessions() as db:
        row = db.get(ProjectSchedule, project["project_id"])
        assert row.last_discovery_at == 1901 and row.state == "NO_CHANGE"
    assert schedule(admin, enabled=False, expected=1).status_code == 201
    assert service.tick(now=5000) == 0


def test_crashed_running_claim_is_reclaimed_after_interval(app, admin, project):
    enable(app, project["project_id"])
    assert schedule(admin).status_code == 201
    with write_transaction(app.state.sessions) as db:
        db.add(
            ProjectSchedule(
                project_id=project["project_id"],
                last_discovery_at=0,
                next_discovery_at=500,
                state="RUNNING",
                reason=None,
            )
        )
    discoverer = FakeDiscoverer()
    service = Scheduler(app.state.sessions, app.state.settings, discoverer)
    assert service.tick(now=400) == 0
    assert service.tick(now=600) == 1


def test_missing_discoverer_blocks_without_looping(app, admin, project):
    enable(app, project["project_id"])
    assert schedule(admin).status_code == 201
    service = Scheduler(app.state.sessions, app.state.settings)
    assert service.tick(now=1000) == 1
    with app.state.sessions() as db:
        row = db.get(ProjectSchedule, project["project_id"])
        assert row.state == "CONFIG_BLOCKED" and row.reason == "CAPABILITY_MISSING"
        assert row.next_discovery_at == 1900
    assert service.tick(now=1000) == 0


def test_late_discovery_cannot_overwrite_successor(app, admin, project):
    enable(app, project["project_id"])
    assert schedule(admin).status_code == 201
    started, release_first = threading.Event(), threading.Event()

    class Blocking:
        def discover(self, project_id):
            started.set()
            assert release_first.wait(timeout=5)
            return {"state": "NO_CHANGE"}

    class Found:
        def discover(self, project_id):
            return {"state": "FOUND"}

    first = Scheduler(app.state.sessions, app.state.settings, Blocking())
    second = Scheduler(app.state.sessions, app.state.settings, Found())
    thread = threading.Thread(target=lambda: first.tick(now=1000))
    thread.start()
    assert started.wait(timeout=5)
    assert second.tick(now=2000) == 1
    release_first.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    with app.state.sessions() as db:
        row = db.get(ProjectSchedule, project["project_id"])
        assert row.state == "FOUND" and row.last_discovery_at == 2000
        assert row.lease_token == 2


@pytest.mark.parametrize("backup_name", ["backup.sqlite", "backup#daily.sqlite"])
def test_restore_validates_and_never_overwrites(app, admin, tmp_path, backup_name):
    source = app.state.settings.database_url.removeprefix("sqlite:///")
    backup = tmp_path / backup_name
    with sqlite3.connect(source) as origin, sqlite3.connect(backup) as target:
        origin.backup(target)
    restored = tmp_path / "restored.sqlite"
    restore_backup(backup, restored)
    assert restored.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(restored) as check:
        assert check.execute("SELECT COUNT(*) FROM admins").fetchone()[0] == 1
        version = check.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == SCHEMA_VERSION
    with pytest.raises(RuntimeError):
        restore_backup(backup, restored)
    competitor = tmp_path / "competitor.sqlite"
    competitor.write_bytes(b"must-preserve")
    with pytest.raises(RuntimeError):
        restore_backup(backup, competitor)
    assert competitor.read_bytes() == b"must-preserve"
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not a database")
    with pytest.raises(RuntimeError):
        restore_backup(corrupt, tmp_path / "never.sqlite")
    wrong = tmp_path / "wrong.sqlite"
    with sqlite3.connect(wrong) as check:
        check.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        check.execute("INSERT INTO alembic_version VALUES ('0001_initial')")
    with pytest.raises(RuntimeError):
        restore_backup(wrong, tmp_path / "wrong-restored.sqlite")
