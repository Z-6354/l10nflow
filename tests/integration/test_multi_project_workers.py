from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.storage.models import Project, ProjectSchedule, Run
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation.executor import Executor
from l10n_platform.workers.runner_main import run_workers


def test_workers_allow_another_project_to_finish_while_one_is_blocked(app, admin, project):
    first = project["project_id"]
    with write_transaction(app.state.sessions) as db:
        other = Project(
            slug="other",
            name="Other",
            adapter_id="t3code",
            owner="test-owner",
            repo_name="other",
            upstream_url="https://github.com/example/other",
            platforms=["web"],
            enabled=True,
            created_at=1,
        )
        db.add(other)
        db.flush()
        second = other.id
        db.get(Project, first).enabled = True
        for pid, origin in ((first, 1), (first, 2), (second, 3)):
            db.add(Run(project_id=pid, created_at=origin, updated_at=origin, spec={}))
    stop, started, unblock, completed = Event(), Event(), Event(), Event()

    def execute(run_id, token):
        with app.state.sessions() as db:
            pid = db.get(Run, run_id).project_id
        if pid == first:
            started.set()
            assert unblock.wait(10)
        else:
            assert started.wait(5)
            with write_transaction(app.state.sessions) as db:
                db.get(Run, run_id).state = "SUCCEEDED"
            completed.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(
            run_workers, SimpleNamespace(claim=app.state.runs.claim, execute=execute), 2, stop
        )
        try:
            assert completed.wait(5)
            assert app.state.runs.claim(1) == []
            response = admin.get("/api/admin/v1/projects/overview")
            rows = {row["project_id"]: row for row in response.json()["data"]}
            assert rows[second]["runs"][0]["state"] == "SUCCEEDED"
        finally:
            stop.set()
            unblock.set()
        worker.result(timeout=10)

    ready, discovered, go = Event(), Event(), Event()
    assert (
        admin.post(
            "/api/admin/v1/configs/schedule/revisions",
            headers={"If-Match": '"0"'},
            json={"schema_version": 1, "content": {"enabled": True}},
        ).status_code
        == 201
    )

    def discover(pid):
        if pid == first:
            ready.set()
            assert go.wait(10)
        else:
            assert ready.wait(5)
            discovered.set()
        return {"state": "NO_CHANGE"}

    scheduler = Scheduler(
        app.state.sessions, app.state.settings, SimpleNamespace(discover=discover)
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        tick = pool.submit(scheduler.tick)
        try:
            assert discovered.wait(5)
        finally:
            go.set()
        assert tick.result(timeout=10) == 2
    with app.state.sessions() as db:
        assert db.get(ProjectSchedule, second).state == "NO_CHANGE"


def test_quota_slots_are_shared_and_leave_capacity_for_another_project(app):
    first = Executor(app.state.sessions, None)
    second = Executor(app.state.sessions, None)

    def reserve(executor, project, owner):
        with write_transaction(app.state.sessions) as db:
            return executor._reserve_quota(db, "shared", project, owner, 30)

    a = reserve(first, "a", "a1")
    assert a and reserve(second, "a", "a2")
    assert reserve(second, "a", "a3") == []
    assert reserve(second, "b", "b1") and reserve(first, "b", "b2")
    assert reserve(first, "c", "c1") == []
    first._release_quota(a, "wrong-owner")
    assert reserve(first, "c", "c1") == []
    second._release_quota(a, "a1")
    assert reserve(first, "c", "c1")
