import hashlib
import io
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import func, select

from l10n_platform.application import scheduled_windows
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact, BuildJob, Project, Release, Run, new_id


@pytest.mark.parametrize(
    "scenario",
    [
        "recovery",
        "expire_during_ingestion",
        "cancel",
        "remove_override",
        "lost_dispatch_receipt",
        "runner_timeout",
        "runner_timeout_twice",
        "legacy_candidate_checkpoint",
        "v2_candidate_checkpoint",
    ],
)
def test_windows_scheduled_checkpoint_survives_worker_reconstruction(
    app, project, admin, monkeypatch, scenario
):
    project_id = project["project_id"]
    run_id = new_id()
    now = int(time.time())
    clock = [now]
    monkeypatch.setattr(scheduled_windows, "time", SimpleNamespace(time=lambda: clock[0]))
    texts = {"apps/desktop/src/i18n/translations/en.json": {"aaaaaaaa": "保存"}}
    sha = "a" * 40
    ref = f"refs/heads/l10nflow/candidate/{run_id}"
    with app.state.sessions.begin() as db:
        db.get(Project, project_id).enabled = True
        db.add(
            Run(
                id=run_id,
                project_id=project_id,
                created_at=now,
                updated_at=now,
                state="RUNNING",
                lease_token=1,
                lease_expires_at=now + 3600,
                spec={
                    "candidate_destination": ["binding", "owner", "mirror", 100],
                    "source_head": sha,
                    "upstream_release_id": 1,
                    "frozen_catalogs": texts,
                },
            )
        )
    build = Mock()
    build.submit.return_value = {"candidate_sha": sha, "candidate_ref": ref, "workflow_id": None}
    runner_timeout = scenario in {"runner_timeout", "runner_timeout_twice"}
    dispatch_scenario = runner_timeout or scenario in {
        "lost_dispatch_receipt",
        "preflight_retry",
        "rate_limited",
    }
    if dispatch_scenario:
        build.submit.return_value["trigger"] = "dispatch"
        build.prepare_dispatch.return_value = {
            "ref": "main",
            "workflow_sha": "d" * 40,
            "workflow_id": 30,
        }

        def send(*args, authorize_send, rejected):
            first = build.dispatch.call_count == 1
            if first and scenario == "preflight_retry":
                raise DomainError("NETWORK_UNAVAILABLE", 503, "before POST", retryable=True)
            authorize_send()
            if first and scenario == "rate_limited":
                rejected()
                raise DomainError("RATE_LIMITED", 429, "rejected", retryable=True)
            if scenario == "lost_dispatch_receipt":
                raise DomainError("NETWORK_UNAVAILABLE", 503, "receipt lost", retryable=True)

        build.dispatch.side_effect = send
        if runner_timeout:
            build.prepare_dispatch.side_effect = [
                {**build.prepare_dispatch.return_value, "dispatch_id": char * 32}
                for char in ("1", "2")
            ]
    builds = app.state.build_service
    install = b"verified fixture bytes"

    def collect(submitted, *, job_id, source_ids, guard, authorize):
        guard()
        if runner_timeout:
            attempt = build.dispatch.call_count
            assert submitted["dispatch_plan"]["dispatch_id"] == str(attempt) * 32
            if attempt == 1 or scenario == "runner_timeout_twice":
                return {
                    "state": "FAILED",
                    "conclusion": "timed_out",
                    "actions_run_id": 50 + attempt,
                }
        elif dispatch_scenario:
            assert submitted["dispatch_plan"] == {
                **build.prepare_dispatch.return_value,
                "send_started_at": now,
            }
        elif submitted["workflow_id"] is None:
            return {"state": "WAITING", "workflow_id": 30}
        else:
            assert submitted["workflow_id"] == 30

        class Input(io.BytesIO):
            def read(self, size=-1):
                if scenario == "expire_during_ingestion":
                    clock[0] = now + 7200
                return super().read(size)

        return builds.ingest_windows_installer(
            job_id,
            Input(install),
            {
                "logical_name": "T3-Code-1.0.1-x64.exe",
                "size": len(install),
                "sha256": hashlib.sha256(install).hexdigest(),
            },
            {
                "state": "READY",
                "actions_run_id": 11,
                "artifact_id": 12,
                "candidate_sha": sha,
                "archive_digest": "sha256:" + "b" * 64,
                **(
                    {
                        "workflow_sha": "d" * 40,
                        "dispatch_id": submitted["dispatch_plan"]["dispatch_id"],
                    }
                    if runner_timeout
                    else {}
                ),
            },
            authorize=authorize,
        )

    build.collect.side_effect = collect
    monkeypatch.setattr(scheduled_windows, "WindowsBuild", lambda *args: build)
    github, delivery, source = Mock(), Mock(), Mock()
    source.open.return_value = nullcontext("fixture")
    settings = app.state.settings.model_copy(
        update={
            "windows_build_repository": "owner/builds",
            "windows_build_repository_id": 101,
            "windows_build_installation_id": 4,
            "public_base_url": "https://downloads.example.test",
            "hosted_build_deadline_seconds": 3600,
        }
    )

    def tick():
        service = scheduled_windows.ScheduledWindows(
            app.state.sessions,
            settings,
            github,
            delivery,
            source,
            builds,
            Mock(),
        )
        return service.tick(
            run_id,
            fence=lambda db: db.get(Run, run_id),
            commit={"github_repo_id": 100},
            frozen_digest=digest(texts),
        )

    if scenario in {"legacy_candidate_checkpoint", "v2_candidate_checkpoint"}:
        from dataclasses import asdict

        from l10n_platform.release import versioning

        with app.state.sessions.begin() as db:
            release = versioning.reserve(db, project_id)
            run = db.get(Run, run_id)
            run.spec = {
                **run.spec,
                "windows_build": {
                    "target": asdict(
                        scheduled_windows.WindowsBuildRepository("owner", "builds", 101, 4)
                    ),
                    "version": release.version,
                    "expires_at": now + 3600,
                    **(
                        {"candidate_policy": "reviewed-packager-v2"}
                        if scenario == "v2_candidate_checkpoint"
                        else {}
                    ),
                },
            }
        assert tick() == {"state": "WAITING"}
        assert build.submit.call_args.kwargs["candidate_policy"] == (
            "reviewed-packager-v2" if scenario == "v2_candidate_checkpoint" else None
        )
        return
    assert tick() == {"state": "WAITING"}
    assert build.submit.call_args.kwargs["candidate_policy"] == "reviewed-packager-v3"
    if runner_timeout:
        assert tick() == {"state": "WAITING"}
        assert tick() == {"state": "WAITING"}
        with app.state.sessions() as db:
            checkpoint = db.get(Run, run_id).spec["windows_build"]
            assert checkpoint["retry_of"] == 51
            assert "dispatch_plan" not in checkpoint["submitted"]
        assert tick() == {"state": "WAITING"}
        result = tick()
        assert result["state"] == ("FAILED" if scenario == "runner_timeout_twice" else "VERIFIED")
        if result["state"] == "VERIFIED":
            assert tick() == result
            with app.state.sessions() as db:
                assert (
                    db.get(BuildJob, checkpoint["job_id"]).result_json["actions"]["workflow_sha"]
                    == "d" * 40
                )
        assert build.dispatch.call_count == 2
        return
    if dispatch_scenario:
        with pytest.raises(DomainError) as error:
            tick()
        assert error.value.code == (
            "RATE_LIMITED" if scenario == "rate_limited" else "NETWORK_UNAVAILABLE"
        )
        with app.state.sessions() as db:
            submitted = db.get(Run, run_id).spec["windows_build"]["submitted"]
            assert ("dispatch_plan" in submitted) == (scenario == "lost_dispatch_receipt")
        if scenario != "lost_dispatch_receipt":
            assert tick() == {"state": "WAITING"}
        assert tick()["state"] == "VERIFIED"
        assert build.dispatch.call_count == (1 if scenario == "lost_dispatch_receipt" else 2)
        return
    if scenario == "remove_override":
        settings.windows_build_repository = None
        resolve = Mock(
            side_effect=AssertionError("must not provision during in-flight target change")
        )
        monkeypatch.setattr(scheduled_windows.WindowsRepositoryProvisioner, "resolve", resolve)
        with pytest.raises(DomainError) as caught:
            tick()
        assert caught.value.code == "SOURCE_CONFLICT"
        resolve.assert_not_called()
        return
    assert tick() == {"state": "WAITING", "workflow_id": 30}
    if scenario == "cancel":
        app.state.runs.cancel(run_id)
        with app.state.sessions() as db:
            job = db.scalar(select(BuildJob))
            assert (job.state, job.result_json) == ("CANCELLED", {"error": "CANCELLED"})
        return
    if scenario == "expire_during_ingestion":
        with pytest.raises(DomainError) as caught:
            tick()
        assert caught.value.code == "BUILD_INVALID"
        app.state.runs._fail(run_id, 1, caught.value.code, False, None)
        with app.state.sessions() as db:
            job = db.scalar(select(BuildJob))
            assert (job.state, job.result_json) == ("FAILED", {"error": "BUILD_INVALID"})
            assert db.scalar(select(Artifact)) is None
        failed_run_id = run_id
        run_id = new_id()
        clock[0] = now
        with app.state.sessions.begin() as db:
            failed = db.get(Run, failed_run_id)
            db.add(
                Run(
                    id=run_id,
                    project_id=project_id,
                    state="RUNNING",
                    lease_token=1,
                    lease_expires_at=now + 3600,
                    created_at=now,
                    updated_at=now,
                    spec={
                        key: value for key, value in failed.spec.items() if key != "windows_build"
                    },
                )
            )
        assert tick() == {"state": "WAITING"}
        assert build.submit.call_args.kwargs["version"] == "1.0.1"
        with app.state.sessions() as db:
            jobs = list(db.scalars(select(BuildJob)))
            assert {item.release_id for item in jobs} == {job.release_id}
            assert sorted(item.state for item in jobs) == ["FAILED", "RUNNING"]
            assert db.scalar(select(func.count()).select_from(Release)) == 1
        replay = admin.post(f"/api/admin/v1/builds/{job.id}/run")
        assert replay.status_code == 409, replay.text
        assert replay.json()["code"] == "PRECONDITION_FAILED"
        return
    result = tick()
    assert result["state"] == "VERIFIED"
    clock[0] = now + 7201
    github.network_snapshot.side_effect = AssertionError(
        "must not call network after verified receipt"
    )
    assert tick() == result
    assert build.collect.call_count == 2
    app.state.runs.cancel(run_id)
    with app.state.sessions() as db:
        assert db.scalar(select(BuildJob)).state == "VERIFIED"
    build.submit.assert_called_once()
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Release)) == 1
        assert db.scalar(select(func.count()).select_from(BuildJob)) == 1
        artifact = db.get(Artifact, result["artifacts"][0]["artifact_id"])
        assert artifact.visibility == "private"
        assert db.get(Release, artifact.release_id).state == "RESERVED"
        assert db.get(Run, run_id).spec["windows_build"]["submitted"]["workflow_id"] == 30
