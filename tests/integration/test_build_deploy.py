import hashlib
import io
import os
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy import select

from l10n_platform.application.build_service import FixtureRunner
from l10n_platform.application.run_service import LeaseLost
from l10n_platform.artifacts.maintenance import prune
from l10n_platform.domain.errors import DomainError
from l10n_platform.release import retention, versioning
from l10n_platform.storage.models import (
    Artifact,
    AuditEvent,
    BuildJob,
    Deployment,
    DownloadEvent,
    Run,
    UsageEvent,
    new_id,
)
from l10n_platform.storage.transactions import write_transaction

PREFIX = "/api/admin/v1"
SHA = "b" * 40
TOOLCHAIN = "sha256:" + "c" * 64


def bundle(text):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("index.html", text)
    return buffer.getvalue()


def make_release(app, project_id, state="PUBLISHED"):
    with write_transaction(app.state.sessions) as db:
        release = versioning.reserve(db, project_id)
        release.state = state
        return release.id, release.version


def test_build_result_is_verified_and_stored(app, m3):
    admin = m3["admin"]
    runner = FixtureRunner()
    app.state.build_service.runner = runner
    _, version = make_release(app, m3["project_id"])
    created = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/builds",
        json={
            "release_version": version,
            "platform": "web",
            "arch": "x64",
            "candidate_sha": SHA,
            "toolchain_digest": TOOLCHAIN,
        },
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["data"]["id"]
    data = bundle("hello")
    import hashlib

    runner.results[job_id] = {
        "status": "success",
        "job_id": job_id,
        "candidate_sha": SHA,
        "toolchain_digest": TOOLCHAIN,
        "unsigned_artifacts": [
            {
                "logical_name": "bundle.zip",
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
        ],
        "contents": {"bundle.zip": data},
        "report_digest": "sha256:report",
        "runner_attestation": {},
    }
    run = admin.post(f"{PREFIX}/builds/{job_id}/run")
    assert run.status_code == 200, run.text
    assert run.json()["data"]["state"] == "VERIFIED"
    with app.state.sessions() as db:
        assert db.get(BuildJob, job_id).state == "VERIFIED"
        artifact = db.scalar(
            select(Artifact).where(
                Artifact.project_id == m3["project_id"], Artifact.stage == "unsigned"
            )
        )
        assert artifact.sha256 == hashlib.sha256(data).hexdigest()


def test_tampered_build_result_is_rejected(app, m3):
    admin = m3["admin"]
    runner = FixtureRunner()
    app.state.build_service.runner = runner
    _, version = make_release(app, m3["project_id"])
    created = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/builds",
        json={
            "release_version": version,
            "platform": "web",
            "arch": "x64",
            "candidate_sha": SHA,
            "toolchain_digest": TOOLCHAIN,
        },
    )
    job_id = created.json()["data"]["id"]
    data = bundle("hello")
    runner.results[job_id] = {
        "status": "success",
        "job_id": job_id,
        "candidate_sha": SHA,
        "toolchain_digest": TOOLCHAIN,
        "unsigned_artifacts": [
            {"logical_name": "bundle.zip", "sha256": "0" * 64, "size": len(data)}
        ],
        "contents": {"bundle.zip": data},
    }
    run = admin.post(f"{PREFIX}/builds/{job_id}/run")
    assert run.status_code == 409
    with app.state.sessions() as db:
        assert db.get(BuildJob, job_id).state == "FAILED"


def test_missing_runner_blocks_build(app, m3):
    admin = m3["admin"]
    _, version = make_release(app, m3["project_id"])
    created = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/builds",
        json={
            "release_version": version,
            "platform": "web",
            "arch": "x64",
            "candidate_sha": SHA,
            "toolchain_digest": TOOLCHAIN,
        },
    )
    job_id = created.json()["data"]["id"]
    run = admin.post(f"{PREFIX}/builds/{job_id}/run")
    assert run.status_code == 409 and run.json()["code"] == "CAPABILITY_MISSING"


def test_web_deploy_switches_atomically_and_records_receipt(app, m3):
    admin = m3["admin"]
    release_id, version = make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        first = app.state.artifact_store.put(
            db, m3["project_id"], bundle("one"), "web_bundle", release_id=release_id, stage="final"
        )
        first_id = first.id
    deployed = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/deployments",
        json={
            "release_version": version,
            "artifact_id": first_id,
        },
    )
    assert deployed.status_code == 201, deployed.text
    assert deployed.json()["data"]["state"] == "DEPLOYED"
    target = app.state.settings.deploy_root / m3["project_id"]
    assert (target / "current/index.html").read_text() == "one"
    first_current = os.readlink(target / "current")
    with write_transaction(app.state.sessions) as db:
        second = app.state.artifact_store.put(
            db, m3["project_id"], bundle("two"), "web_bundle", release_id=release_id, stage="final"
        )
        second_id = second.id
    again = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/deployments",
        json={
            "release_version": version,
            "artifact_id": second_id,
        },
    )
    assert again.status_code == 201
    assert (target / "current/index.html").read_text() == "two"
    assert again.json()["data"]["previous_ref"] == first_current
    with app.state.sessions() as db:
        rows = list(db.scalars(select(Deployment).order_by(Deployment.created_at)))
        assert [row.state for row in rows] == ["DEPLOYED", "DEPLOYED"]
        assert all(row.receipt_digest.startswith("sha256:") for row in rows)


def test_web_deploy_trims_old_versions_using_project_override(app, m3):
    project_id = m3["project_id"]
    response = m3["admin"].post(
        f"{PREFIX}/projects/{project_id}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"release_retention_count": 1}},
    )
    assert response.status_code == 201, response.text
    for text in ("one", "two"):
        with write_transaction(app.state.sessions) as db:
            release = versioning.reserve(db, project_id, "web")
            release.state = "PUBLISHED"
            artifact = app.state.artifact_store.put(
                db, project_id, bundle(text), "web_bundle", release_id=release.id, stage="final"
            )
            version, artifact_id = release.version, artifact.id
        deployment = app.state.deploy_service.deploy(project_id, version, artifact_id)
    target = app.state.settings.deploy_root / project_id
    assert (target / "current/index.html").read_text() == "two"
    assert list((target / "versions").iterdir()) == [target / deployment.current_ref]


@pytest.mark.parametrize(
    ("interrupt_at", "has_previous", "scheduled"),
    [
        ("health_check", False, False),
        ("health_check", True, False),
        ("receipt", False, False),
        ("receipt", True, False),
        ("health_check", True, True),
    ],
)
def test_interrupted_web_deploy_rolls_back_on_restart(
    app, m3, monkeypatch, interrupt_at, has_previous, scheduled
):
    from fastapi.testclient import TestClient

    from l10n_platform.main import create_app
    from l10n_platform.workers import runner_main

    class Interrupted(BaseException):
        pass

    project_id = m3["project_id"]
    release_id, version = make_release(app, project_id)
    with write_transaction(app.state.sessions) as db:
        old = app.state.artifact_store.put(
            db, project_id, bundle("old"), "web_bundle", release_id=release_id, stage="final"
        )
        new = app.state.artifact_store.put(
            db, project_id, bundle("new"), "web_bundle", release_id=release_id, stage="final"
        )
        old_id, artifact_id, target_ref = old.id, new.id, f"versions/{new.sha256}"

    service = app.state.deploy_service
    current = app.state.settings.deploy_root / project_id / "current"
    previous = service.deploy(project_id, version, old_id).current_ref if has_previous else None
    real_replace = os.replace

    def replace(source, destination, *args, **kwargs):
        if destination == current and os.readlink(source) == target_ref:
            with app.state.sessions() as db:
                pending = db.scalar(select(Deployment).where(Deployment.artifact_id == artifact_id))
                assert pending.state == "DEPLOYING"
                assert pending.previous_ref == previous
                assert pending.receipt["target_version_ref"] == target_ref
        return real_replace(source, destination, *args, **kwargs)

    def interrupt(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", replace)
        if interrupt_at == "health_check":
            patch.setattr(service.deployer, "health_hook", interrupt)
        else:
            patch.setattr(service, "_finish", interrupt)
        with pytest.raises(Interrupted):
            service.deploy(
                project_id, version, artifact_id, operation_id=new_id() if scheduled else None
            )
    assert os.readlink(current) == target_ref

    restarted = create_app(app.state.settings)
    with TestClient(restarted):
        if scheduled:
            assert os.readlink(current) == target_ref
            # Exercise runner startup without starting the worker loop.
            monkeypatch.setattr(runner_main, "run_workers", lambda *args, **kwargs: None)
            runner_main.runner(app.state.settings)
        assert restarted.state.deploy_service.deployer.current_ref(project_id) == previous
        if has_previous:
            assert (current / "index.html").read_text() == "old"
        else:
            assert not current.is_symlink()
        with restarted.state.sessions() as db:
            recovered = db.scalar(select(Deployment).where(Deployment.artifact_id == artifact_id))
            assert recovered.state == "DEPLOY_FAILED"
            assert recovered.previous_ref == recovered.current_ref == previous


def test_retry_after_interrupted_switch_uses_last_healthy_pointer(app, m3):
    class Interrupted(BaseException):
        pass

    project_id = m3["project_id"]
    release_id, version = make_release(app, project_id)
    with write_transaction(app.state.sessions) as db:
        old = app.state.artifact_store.put(
            db, project_id, bundle("old"), "web_bundle", release_id=release_id, stage="final"
        )
        new = app.state.artifact_store.put(
            db, project_id, bundle("new"), "web_bundle", release_id=release_id, stage="final"
        )
        old_id, artifact_id = old.id, new.id

    service = app.state.deploy_service
    previous = service.deploy(project_id, version, old_id).current_ref
    operation_id = new_id()

    def interrupt(artifact):
        raise Interrupted

    service.deployer.health_hook = interrupt
    with pytest.raises(Interrupted):
        service.deploy(project_id, version, artifact_id, operation_id=operation_id)

    def unhealthy(artifact):
        raise OSError("injected health failure")

    service.deployer.health_hook = unhealthy
    with pytest.raises(DomainError) as error:
        service.deploy(project_id, version, artifact_id, operation_id=operation_id)
    assert error.value.code == "DEPLOY_FAILED"
    assert service.deployer.current_ref(project_id) == previous
    with app.state.sessions() as db:
        failed = db.scalars(select(Deployment).where(Deployment.artifact_id == artifact_id)).one()
        assert failed.state == "DEPLOY_FAILED"
        assert failed.previous_ref == failed.current_ref == previous


def test_invalid_bundle_does_not_replace_current(app, m3):
    admin = m3["admin"]
    release_id, version = make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        good = app.state.artifact_store.put(
            db, m3["project_id"], bundle("good"), "web_bundle", release_id=release_id, stage="final"
        )
        good_id = good.id
    assert (
        admin.post(
            f"{PREFIX}/projects/{m3['project_id']}/deployments",
            json={"release_version": version, "artifact_id": good_id},
        ).status_code
        == 201
    )
    target = app.state.settings.deploy_root / m3["project_id"]
    current = os.readlink(target / "current")
    with write_transaction(app.state.sessions) as db:
        bad = app.state.artifact_store.put(
            db, m3["project_id"], b"not-a-zip", "web_bundle", release_id=release_id, stage="final"
        )
        bad_id = bad.id
    response = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/deployments",
        json={"release_version": version, "artifact_id": bad_id},
    )
    assert response.status_code == 409
    assert os.readlink(target / "current") == current
    with app.state.sessions() as db:
        states = [row.state for row in db.scalars(select(Deployment))]
        assert "DEPLOY_FAILED" in states


def test_usage_and_download_statistics(app, m3):
    admin = m3["admin"]
    now = int(time.time())
    with write_transaction(app.state.sessions) as db:
        artifact = app.state.artifact_store.put(db, m3["project_id"], b"stats", "web_bundle")
        artifact_id = artifact.id
        db.add_all(
            [
                UsageEvent(
                    request_id="r1",
                    project_id=m3["project_id"],
                    model_id="m1",
                    input_tokens=10,
                    output_tokens=5,
                    cached_tokens=2,
                    usage_status="REAL",
                    created_at=now,
                ),
                UsageEvent(
                    request_id="r2",
                    project_id=m3["project_id"],
                    model_id="m1",
                    input_tokens=20,
                    output_tokens=7,
                    cached_tokens=0,
                    usage_status="REAL",
                    created_at=now,
                ),
            ]
        )
        db.add_all(
            [
                DownloadEvent(
                    artifact_id=artifact_id,
                    source="platform",
                    bytes=100,
                    outcome="full",
                    created_at=now,
                ),
                DownloadEvent(
                    artifact_id=artifact_id,
                    source="platform",
                    bytes=10,
                    outcome="range",
                    created_at=now,
                ),
            ]
        )
    usage = admin.get(f"{PREFIX}/stats/usage?project_id={m3['project_id']}")
    assert usage.status_code == 200
    row = usage.json()["data"][0]
    assert (
        row["model_id"],
        row["calls"],
        row["input_tokens"],
        row["output_tokens"],
        row["cached_tokens"],
    ) == ("m1", 2, 30, 12, 2)
    downloads = admin.get(f"{PREFIX}/stats/downloads?artifact_id={artifact_id}")
    rows = {row["outcome"]: row for row in downloads.json()["data"]}
    assert rows["full"]["bytes"] == 100 and rows["full"]["requests"] == 1
    assert rows["range"]["bytes"] == 10


def test_retention_during_deploy_keeps_pending_artifact(app, m3):
    project_id = m3["project_id"]
    base = int(time.time()) - 100
    with write_transaction(app.state.sessions) as db:
        old = versioning.reserve(db, project_id)
        old.state, old.published_at = "PUBLISHED", base
        old.release_lock = {"artifact_ids": []}
        new = versioning.reserve(db, project_id)
        new.state, new.published_at = "PUBLISHED", base + 10
        new.release_lock = {"artifact_ids": []}
        old_artifact = app.state.artifact_store.put(
            db,
            project_id,
            bundle("old"),
            "web_bundle",
            release_id=old.id,
            stage="final",
        )
        app.state.artifact_store.put(
            db,
            project_id,
            bundle("new"),
            "web_bundle",
            release_id=new.id,
            stage="final",
        )
        old_id, old_version, artifact_id = old.id, old.version, old_artifact.id

    service = app.state.deploy_service

    def hook(artifact):
        with app.state.sessions() as db:
            pending = db.scalar(
                select(Deployment).where(
                    Deployment.release_id == old_id,
                    Deployment.artifact_id == artifact.id,
                )
            )
            assert pending is not None and pending.state == "DEPLOYING"
        with write_transaction(app.state.sessions) as db:
            assert retention.enforce(db, project_id, 1) == []

    service.deployer.health_hook = hook
    row = service.deploy(project_id, old_version, artifact_id)
    assert row.state == "DEPLOYED"
    with app.state.sessions() as db:
        assert db.get(Deployment, row.id).state == "DEPLOYED"
        assert db.get(Artifact, artifact_id) is not None


def test_unpublished_release_cannot_be_deployed(app, m3):
    admin = m3["admin"]
    release_id, version = make_release(app, m3["project_id"], state="RESERVED")
    with write_transaction(app.state.sessions) as db:
        artifact = app.state.artifact_store.put(
            db,
            m3["project_id"],
            bundle("draft"),
            "web_bundle",
            release_id=release_id,
            stage="final",
        )
        artifact_id = artifact.id
    response = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/deployments",
        json={"release_version": version, "artifact_id": artifact_id},
    )
    assert response.status_code == 409
    target = app.state.settings.deploy_root / m3["project_id"]
    assert not (target / "current").exists()


def test_failed_deployment_receipt_keeps_real_pointers(app, m3):
    admin = m3["admin"]
    release_id, version = make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        good = app.state.artifact_store.put(
            db, m3["project_id"], bundle("good"), "web_bundle", release_id=release_id, stage="final"
        )
        good_id = good.id
    assert (
        admin.post(
            f"{PREFIX}/projects/{m3['project_id']}/deployments",
            json={"release_version": version, "artifact_id": good_id},
        ).status_code
        == 201
    )
    target = app.state.settings.deploy_root / m3["project_id"]
    current = os.readlink(target / "current")
    with write_transaction(app.state.sessions) as db:
        bad = app.state.artifact_store.put(
            db, m3["project_id"], b"not-a-zip", "web_bundle", release_id=release_id, stage="final"
        )
        bad_id = bad.id
    response = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/deployments",
        json={"release_version": version, "artifact_id": bad_id},
    )
    assert response.status_code == 409
    with app.state.sessions() as db:
        failed = db.scalar(select(Deployment).where(Deployment.state == "DEPLOY_FAILED"))
        assert failed.previous_ref == current
        assert failed.current_ref == current
        assert failed.receipt["previous"] == current and failed.receipt["current"] == current


def test_concurrent_deployments_cannot_roll_back_a_later_success(app, m3):
    import threading

    from l10n_platform.domain.errors import DomainError

    release_id, version = make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        old = app.state.artifact_store.put(
            db, m3["project_id"], bundle("old"), "web_bundle", release_id=release_id, stage="final"
        )
        first = app.state.artifact_store.put(
            db, m3["project_id"], bundle("A"), "web_bundle", release_id=release_id, stage="final"
        )
        second = app.state.artifact_store.put(
            db, m3["project_id"], bundle("B"), "web_bundle", release_id=release_id, stage="final"
        )
        old_id, first_id, second_id = old.id, first.id, second.id
    service = app.state.deploy_service
    service.deploy(m3["project_id"], version, old_id)
    target = app.state.settings.deploy_root / m3["project_id"]
    old_current = os.readlink(target / "current")
    started, release_first = threading.Event(), threading.Event()

    def hook(artifact):
        if artifact.id == first_id:
            started.set()
            assert release_first.wait(timeout=5)
            raise DomainError("DEPLOY_FAILED", 503, "injected health failure")

    service.deployer.health_hook = hook
    errors = []

    def run(artifact_id):
        try:
            service.deploy(m3["project_id"], version, artifact_id)
        except DomainError as error:
            errors.append(error.code)

    first_thread = threading.Thread(target=run, args=(first_id,))
    first_thread.start()
    assert started.wait(timeout=5)
    second_thread = threading.Thread(target=run, args=(second_id,))
    second_thread.start()
    release_first.set()
    first_thread.join(timeout=10)
    second_thread.join(timeout=10)
    assert not first_thread.is_alive() and not second_thread.is_alive()
    assert errors == ["DEPLOY_FAILED"]
    assert (target / "current/index.html").read_text() == "B"
    with app.state.sessions() as db:
        rows = list(db.scalars(select(Deployment).order_by(Deployment.created_at)))
        failed = [row for row in rows if row.state == "DEPLOY_FAILED"][0]
        assert failed.previous_ref == old_current and failed.current_ref == old_current
        succeeded = [row for row in rows if row.state == "DEPLOYED"][-1]
        assert succeeded.previous_ref == old_current


@pytest.mark.parametrize("pause_at", ["before_prepare", "after_health", "before_failure"])
def test_late_deployment_attempt_cannot_overwrite_takeover(app, m3, monkeypatch, pause_at):
    project_id = m3["project_id"]
    release_id, version = make_release(app, project_id)
    run_id, now = new_id(), int(time.time())
    with write_transaction(app.state.sessions) as db:
        db.add(
            Run(
                id=run_id,
                project_id=project_id,
                state="RUNNING",
                lease_token=1,
                lease_expires_at=now + 3600,
                created_at=now,
                updated_at=now,
                spec={},
            )
        )
        artifact_id = app.state.artifact_store.put(
            db,
            project_id,
            bundle("scheduled"),
            "web_bundle",
            release_id=release_id,
        ).id

    service = app.state.deploy_service
    method = "healthy" if pause_at == "after_health" else "prepare"
    original = getattr(service.deployer, method)
    paused, proceed = Event(), Event()

    def pause_first(*args, **kwargs):
        if paused.is_set():
            return original(*args, **kwargs)
        if pause_at == "after_health":
            result = original(*args, **kwargs)
        paused.set()
        assert proceed.wait(timeout=10)
        if pause_at == "before_failure":
            raise RuntimeError("late I/O failure")
        if pause_at == "after_health":
            return result
        return original(*args, **kwargs)

    monkeypatch.setattr(service.deployer, method, pause_first)

    def deploy(token):
        def authorize(db):
            app.state.runs._fence(db, run_id, token)

        return service.deploy(
            project_id, version, artifact_id, authorize=authorize, operation_id=run_id
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(deploy, 1)
        try:
            assert paused.wait(timeout=10)
            with write_transaction(app.state.sessions) as db:
                db.get(Run, run_id).lease_token = 2
            if pause_at == "after_health":
                # The old attempt holds the project lock up to finalization.
                proceed.set()
                with pytest.raises(LeaseLost):
                    late.result(timeout=10)
            winner = deploy(2)
            assert winner.state == "DEPLOYED"
        finally:
            proceed.set()
        with pytest.raises(LeaseLost):
            late.result(timeout=10)

    with app.state.sessions() as db:
        (stored,) = db.scalars(select(Deployment)).all()
        assert (stored.id, stored.state, stored.receipt, stored.receipt_digest) == (
            winner.id,
            "DEPLOYED",
            winner.receipt,
            winner.receipt_digest,
        )
        (event,) = db.scalars(select(AuditEvent).where(AuditEvent.target == stored.id)).all()
        assert event.event == "WEB_DEPLOYED"
    assert service.deployer.current_ref(project_id) == winner.current_ref


def test_malformed_runner_result_fails_cleanly(app, m3):
    admin = m3["admin"]
    runner = FixtureRunner()
    app.state.build_service.runner = runner
    _, version = make_release(app, m3["project_id"])
    job_id = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/builds",
        json={
            "release_version": version,
            "platform": "web",
            "arch": "x64",
            "candidate_sha": SHA,
            "toolchain_digest": TOOLCHAIN,
        },
    ).json()["data"]["id"]
    runner.results[job_id] = {
        "status": "success",
        "job_id": job_id,
        "candidate_sha": SHA,
        "toolchain_digest": TOOLCHAIN,
        "unsigned_artifacts": [None],
        "contents": {},
    }
    response = admin.post(f"{PREFIX}/builds/{job_id}/run")
    assert response.status_code == 409
    with app.state.sessions() as db:
        assert db.get(BuildJob, job_id).state == "FAILED"


def test_runner_exception_marks_build_failed(app, m3):
    admin = m3["admin"]

    class BrokenRunner:
        def submit(self, job):
            raise RuntimeError("runner exploded")

        def reconcile(self, ref):
            raise RuntimeError("unreachable")

    app.state.build_service.runner = BrokenRunner()
    _, version = make_release(app, m3["project_id"])
    job_id = admin.post(
        f"{PREFIX}/projects/{m3['project_id']}/builds",
        json={
            "release_version": version,
            "platform": "web",
            "arch": "x64",
            "candidate_sha": SHA,
            "toolchain_digest": TOOLCHAIN,
        },
    ).json()["data"]["id"]
    response = admin.post(f"{PREFIX}/builds/{job_id}/run")
    assert response.status_code == 409
    with app.state.sessions() as db:
        assert db.get(BuildJob, job_id).state == "FAILED"


def test_health_check_io_error_rolls_back_and_keeps_real_pointers(app, m3, monkeypatch):
    from pathlib import Path

    release_id, version = make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        old = app.state.artifact_store.put(
            db, m3["project_id"], bundle("old"), "web_bundle", release_id=release_id, stage="final"
        )
        new = app.state.artifact_store.put(
            db, m3["project_id"], bundle("new"), "web_bundle", release_id=release_id, stage="final"
        )
        old_id, new_id = old.id, new.id
    service = app.state.deploy_service
    service.deploy(m3["project_id"], version, old_id)
    target = app.state.settings.deploy_root / m3["project_id"]
    old_current = os.readlink(target / "current")
    real_stat = Path.stat
    calls = {"count": 0}

    def flaky_stat(self, *args, **kwargs):
        if str(self).endswith("current/index.html"):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("injected stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    with pytest.raises(DomainError) as error:
        service.deploy(m3["project_id"], version, new_id)
    assert error.value.code == "DEPLOY_FAILED"
    assert error.value.deploy_state["previous"] == old_current
    assert error.value.deploy_state["current"] == old_current
    assert os.readlink(target / "current") == old_current
    assert (target / "current/index.html").read_text() == "old"
    with app.state.sessions() as db:
        failed = db.scalar(select(Deployment).where(Deployment.state == "DEPLOY_FAILED"))
        assert failed.previous_ref == old_current and failed.current_ref == old_current


def test_deploy_consumes_the_verified_handle(app, m3, monkeypatch):
    release_id, version = make_release(app, m3["project_id"])
    with write_transaction(app.state.sessions) as db:
        artifact = app.state.artifact_store.put(
            db,
            m3["project_id"],
            bundle("handle"),
            "web_bundle",
            release_id=release_id,
            stage="final",
        )
        artifact_id = artifact.id

    def fail(*args, **kwargs):
        raise AssertionError("deploy must consume the verified handle")

    monkeypatch.setattr(app.state.artifact_store, "verify", fail)
    monkeypatch.setattr(app.state.artifact_store, "path_for", fail)
    row = app.state.deploy_service.deploy(m3["project_id"], version, artifact_id)
    assert row.state == "DEPLOYED"


def test_windows_actions_ingestion_is_private_fenced_and_idempotent(app, m3):
    project_id = m3["project_id"]
    release_id, version = make_release(app, project_id, state="RESERVED")
    service = app.state.build_service
    with write_transaction(app.state.sessions) as db:
        job_id = service.create(
            db, project_id, version, "windows", "x64", SHA, TOOLCHAIN, "installer"
        ).id
    payload = b"verified fixture installer"
    installer = {
        "logical_name": f"T3-Code-{version}-x64.exe",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
    }
    receipt = {
        "state": "READY",
        "actions_run_id": 12,
        "artifact_id": 24,
        "archive_digest": "sha256:" + "a" * 64,
        "candidate_sha": SHA,
    }
    checks = []

    def authorize(db, row):
        assert db.connection().connection.driver_connection.in_transaction
        checks.append(row.id)

    def ingest(data=payload, evidence=receipt, authorization=authorize):
        return service.ingest_windows_installer(
            job_id, io.BytesIO(data), installer, evidence, authorize=authorization
        )

    with pytest.raises(DomainError) as caught:
        ingest(payload + b"changed")
    assert caught.value.code == "ARTIFACT_MISMATCH"
    with app.state.sessions() as db:
        assert db.get(BuildJob, job_id).state == "PENDING"
        assert db.scalar(select(Artifact).where(Artifact.release_id == release_id)) is None

    class RevokingReader(io.BytesIO):
        def read(self, n=-1):
            assert n <= len(payload) + 1
            # Prune gets a real separate BEGIN IMMEDIATE and must leave live staging alone.
            prune(app.state.artifact_store, app.state.sessions, older_than_seconds=0, apply=True)
            self.revoked = True
            return super().read(n)

    reader = RevokingReader(payload)
    reader.revoked = False

    def authorization(db, row):
        if reader.revoked:
            raise DomainError("CREDENTIAL_REVOKED", 409, "revoked during staging")

    with pytest.raises(DomainError) as caught:
        service.ingest_windows_installer(
            job_id, reader, installer, receipt, authorize=authorization
        )
    assert caught.value.code == "CREDENTIAL_REVOKED"
    with app.state.sessions() as db:
        assert db.get(BuildJob, job_id).state == "PENDING"
    assert not list(app.state.artifact_store.root.glob(".incoming-*"))
    assert not (app.state.artifact_store.root / "sha256" / installer["sha256"]).exists()

    def revoked(db, row):
        raise DomainError("CREDENTIAL_REVOKED", 409, "revoked")

    with pytest.raises(DomainError) as caught:
        ingest(authorization=revoked)
    assert caught.value.code == "CREDENTIAL_REVOKED"
    result = ingest()
    assert result["state"] == "VERIFIED"
    assert ingest(b"") == result  # Verified retries do not re-read or create a new blob.
    with pytest.raises(DomainError) as caught:
        ingest(evidence={**receipt, "artifact_id": 25})
    assert caught.value.code == "ARTIFACT_MISMATCH"
    with app.state.sessions() as db:
        (artifact,) = db.scalars(select(Artifact).where(Artifact.release_id == release_id)).all()
        assert (artifact.visibility, artifact.stage, artifact.candidate_sha) == (
            "private",
            "unsigned",
            SHA,
        )
        assert artifact.id == result["artifacts"][0]["artifact_id"]
    assert checks == [job_id] * 5
