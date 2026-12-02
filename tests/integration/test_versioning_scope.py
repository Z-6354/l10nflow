from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.release import versioning
from l10n_platform.storage.models import Release, Run, UpstreamRelease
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


def _hosted_run(db, project_id, *, state="RUNNING", head="a" * 40, upstream_id=7):
    run = Run(
        project_id=project_id,
        state=state,
        spec={"source_head": head, "upstream_release_id": upstream_id},
        created_at=1,
        updated_at=1,
    )
    db.add(run)
    db.flush()
    return run


def _claim_windows_release(db, run):
    release = versioning.reserve_hosted_build(db, run, "windows")
    run.spec = {**run.spec, "windows_build": {"version": release.version}}
    return release


def test_hosted_retry_claims_same_reservation_once_across_concurrent_writers(app, project):
    project_id = project["project_id"]
    sessions = app.state.sessions
    with write_transaction(sessions) as db:
        for upstream_id in (7, 8):
            db.add(
                UpstreamRelease(
                    project_id=project_id,
                    github_release_id=upstream_id,
                    repository="example/upstream",
                    tag="v0.1.13",
                    commit_sha="a" * 40,
                    discovered_at=1,
                )
            )
        old = _hosted_run(db, project_id, state="FAILED")
        release = _claim_windows_release(db, old)
        # The other platform already published the matching downstream version.
        linux = versioning.reserve(db, project_id, "linux")
        linux.state = "PUBLISHED"
        assert linux.version == release.version == "1.0.1"
        release_id = release.id
        retry_ids = [_hosted_run(db, project_id, upstream_id=8).id for _ in range(2)]

    barrier = Barrier(2)

    def retry(run_id):
        barrier.wait(timeout=5)
        try:
            with write_transaction(sessions) as db:
                run = db.get(Run, run_id)
                release = _claim_windows_release(db, run)
                assert versioning.reserve_hosted_build(db, run, "windows").id == release.id
                return release.id
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(retry, retry_ids)) == sorted([release_id, "OPERATION_RUNNING"])
    with sessions() as db:
        rows = list(db.scalars(select(Release.version).where(Release.platform == "windows")))
        assert rows == ["1.0.1"]


@pytest.mark.parametrize("blocker", ["upstream_changed", "pending_job", "staged", "published"])
def test_hosted_build_keeps_existing_version_when_not_safe_to_reuse(app, project, blocker):
    with write_transaction(app.state.sessions) as db:
        project_id = project["project_id"]
        old = _hosted_run(db, project_id, state="FAILED")
        release = _claim_windows_release(db, old)
        if blocker == "pending_job":
            app.state.build_service.create(
                db,
                project_id,
                release.version,
                "windows",
                "x64",
                "c" * 40,
                "sha256:" + "c" * 64,
                "installer",
            )
        elif blocker == "staged":
            app.state.artifact_store.put(
                db,
                project_id,
                b"verified artifact",
                "installer",
                release_id=release.id,
            )
        elif blocker == "published":
            release.state = "PUBLISHED"
        head = "b" * 40 if blocker == "upstream_changed" else "a" * 40
        retry = _hosted_run(db, project_id, head=head)
        new = _claim_windows_release(db, retry)
        assert (release.version, new.version) == ("1.0.1", "1.0.2")
