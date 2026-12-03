import base64
import gzip
import hashlib
import io
import json
import subprocess
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import func, select

from l10n_platform.adapters.github.actions import ARTIFACT_NAME, GithubWindowsActions
from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.application import candidate_commit, scheduled_windows
from l10n_platform.application.upstream_release_source import UpstreamReleaseSource
from l10n_platform.application.windows_collection import WindowsCollection
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    Artifact,
    BuildJob,
    Project,
    Release,
    Run,
    UpstreamRelease,
    new_id,
)


@pytest.mark.parametrize(
    "scenario",
    [
        "recovery",
        "expire_during_ingestion",
        "ready_artifacts_missing",
        "ready_network_error_crosses_deadline",
        "slow_collection",
        "expired_wait",
        "expired_wait_network_error",
        "network_error_crosses_deadline",
        "late_first_ready",
        "ready_crosses_deadline",
        "delayed_dispatch",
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
    app, project, monkeypatch, tmp_path, scenario
):
    project_id = project["project_id"]
    run_id = new_id()
    now = int(time.time())
    clock = [now]
    monkeypatch.setattr(
        scheduled_windows,
        "time",
        SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
    )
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
        "delayed_dispatch",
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

    def collect(submitted, *, job_id, source_ids, guard, authorize, begin_collection):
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
                "send_started_at": now + (3500 if scenario == "delayed_dispatch" else 0),
            }
        elif submitted["workflow_id"] is None:
            return {"state": "WAITING", "workflow_id": 30}
        else:
            assert submitted["workflow_id"] == 30

        if scenario == "ready_crosses_deadline":
            clock[0] = now + 3601
        begin_collection()
        if scenario == "slow_collection":
            clock[0] += 60
            guard()

        class Input(io.BytesIO):
            def read(self, size=-1):
                if scenario == "expire_during_ingestion" and build.collect.call_count == 2:
                    clock[0] = now + 3601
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
    if scenario == "delayed_dispatch":
        clock[0] = now + 3500
        assert tick() == {"state": "WAITING"}
        with app.state.sessions() as db:
            assert db.get(Run, run_id).spec["windows_build"]["expires_at"] == now + 7100
        clock[0] = now + 3700
        assert tick()["state"] == "VERIFIED"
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
    if scenario == "expired_wait":
        clock[0] = now + 3600
        with pytest.raises(DomainError) as error:
            tick()
        assert error.value.code == "BUILD_INVALID" and not error.value.retryable
        return
    assert tick() == {"state": "WAITING", "workflow_id": 30}
    if scenario in {
        "expired_wait_network_error",
        "network_error_crosses_deadline",
        "late_first_ready",
        "ready_crosses_deadline",
    }:
        already_expired = scenario in {"expired_wait_network_error", "late_first_ready"}
        clock[0] = now + (3601 if already_expired else 3599)
        if scenario == "expired_wait_network_error":
            build.collect.side_effect = DomainError(
                "NETWORK_UNAVAILABLE", 503, "offline", retryable=True
            )
        elif scenario == "network_error_crosses_deadline":

            def reconcile_offline(*args, **kwargs):
                clock[0] = now + 3601
                raise DomainError("GITHUB_UNAVAILABLE", 503, "offline", retryable=True)

            build.collect.side_effect = reconcile_offline
        with pytest.raises(DomainError) as caught:
            tick()
        assert (caught.value.code, caught.value.retryable) == ("BUILD_INVALID", False)
        assert build.collect.call_count == (1 if already_expired else 2)
        app.state.runs._fail(run_id, 1, caught.value.code, caught.value.retryable, None)
        with app.state.sessions() as db:
            run = db.get(Run, run_id)
            checkpoint = run.spec["windows_build"]
            assert "ready_at" not in checkpoint
            assert (run.state, run.error_code) == ("FAILED", "BUILD_INVALID")
            assert db.get(BuildJob, checkpoint["job_id"]).state == "FAILED"
            assert db.scalar(select(Artifact)) is None
        return
    if scenario == "slow_collection":
        clock[0] = now + 3599
        assert tick()["state"] == "VERIFIED"
        assert clock[0] > now + 3600
        return
    if scenario == "cancel":
        app.state.runs.cancel(run_id)
        with app.state.sessions() as db:
            job = db.scalar(select(BuildJob))
            assert (job.state, job.result_json) == ("CANCELLED", {"error": "CANCELLED"})
        return
    if scenario in {"ready_artifacts_missing", "ready_network_error_crosses_deadline"}:
        client = Mock()
        actions = GithubWindowsActions(client, "owner", "builds", 101, 30, "token")
        actions.download = Mock(
            side_effect=DomainError(
                "NETWORK_UNAVAILABLE", 503, "download timed out", retryable=True
            )
        )
        actions_run = {
            "id": 11,
            "workflow_id": 30,
            "head_sha": sha,
            "head_branch": ref.removeprefix("refs/heads/"),
            "event": "push",
            "repository": {"id": 101},
            "head_repository": {"id": 101},
            "status": "completed",
            "conclusion": "success",
        }
        client.json.side_effect = [
            {"total_count": 1, "workflow_runs": [actions_run]},
            {
                "total_count": 1,
                "artifacts": [
                    {
                        "name": ARTIFACT_NAME,
                        "id": 12,
                        "size_in_bytes": 42,
                        "digest": "sha256:" + "b" * 64,
                        "expired": False,
                    }
                ],
            },
            {"total_count": 1, "workflow_runs": [actions_run]},
            {"total_count": 0, "artifacts": []},
        ]
        collection = WindowsCollection(builds, tmp_path)
        build.collect.side_effect = lambda submitted, **kwargs: collection.collect(
            actions,
            ref=submitted["candidate_ref"],
            candidate_sha=submitted["candidate_sha"],
            version="1.0.1",
            **{key: value for key, value in kwargs.items() if key != "source_ids"},
        )
        clock[0] = ready_at = now + 3599
        with pytest.raises(DomainError) as caught:
            tick()
        assert (caught.value.code, caught.value.retryable) == ("NETWORK_UNAVAILABLE", True)
        with app.state.sessions() as db:
            checkpoint = db.get(Run, run_id).spec["windows_build"]
            assert checkpoint["ready_at"] == ready_at
            assert db.get(BuildJob, checkpoint["job_id"]).state == "RUNNING"

        deadline = ready_at + 7200
        clock[0] = deadline - 1
        assert tick() == {"state": "WAITING", "actions_run_id": 11}

        if scenario == "ready_network_error_crosses_deadline":

            def reconcile_offline(*args):
                clock[0] = deadline
                raise DomainError("GITHUB_UNAVAILABLE", 503, "offline", retryable=True)

            client.json.side_effect = reconcile_offline
        else:
            client.json.side_effect = [
                {"total_count": 1, "workflow_runs": [actions_run]},
                {"total_count": 0, "artifacts": []},
            ]
            clock[0] = deadline + 1
        with pytest.raises(DomainError) as terminal:
            tick()
        assert (terminal.value.code, terminal.value.retryable) == ("BUILD_INVALID", False)
        assert client.json.call_count == (
            5 if scenario == "ready_network_error_crosses_deadline" else 4
        )
        actions.download.assert_called_once()
        build.submit.assert_called_once()
        app.state.runs._fail(run_id, 1, terminal.value.code, terminal.value.retryable, None)
        with app.state.sessions() as db:
            run = db.get(Run, run_id)
            assert (run.state, run.error_code) == ("FAILED", "BUILD_INVALID")
            assert db.get(BuildJob, checkpoint["job_id"]).state == "FAILED"
            assert db.scalar(select(Artifact)) is None
        return
    if scenario == "expire_during_ingestion":
        with pytest.raises(DomainError) as caught:
            tick()
        assert (caught.value.code, caught.value.retryable) == ("NETWORK_UNAVAILABLE", True)
        app.state.runs._fail(run_id, 1, caught.value.code, caught.value.retryable, None)
        with app.state.sessions.begin() as db:
            run = db.get(Run, run_id)
            checkpoint = run.spec["windows_build"]
            job_id = checkpoint["job_id"]
            assert checkpoint["ready_at"] == now < checkpoint["expires_at"]
            assert run.state == "WAITING_NETWORK"
            assert db.get(BuildJob, job_id).state == "RUNNING"
            assert db.scalar(select(Artifact)) is None
            run.state = "RUNNING"
        assert clock[0] > now + 3600
        assert tick()["job_id"] == job_id
        build.submit.assert_called_once()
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


@pytest.mark.parametrize("prep_seconds", [3599, 3601])
def test_patch_upgrade_rebuilds_from_blobless_locked_commit(
    app, project, tmp_path, monkeypatch, prep_seconds
):
    upstream = tmp_path / "upstream"
    upstream.mkdir()

    def git(*args, cwd=upstream):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    git("init")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "uploadpack.allowFilter", "true")
    git("config", "uploadpack.allowAnySHA1InWant", "true")
    path = candidate_commit.WINDOWS_PACKAGER
    (upstream / path).parent.mkdir(parents=True)
    (upstream / path).write_text("export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = 100;\n")
    (upstream / "unrelated.txt").write_text("unrelated blob")
    git("add", ".")
    git("commit", "-m", "Locked upstream")
    head = git("rev-parse", "HEAD")
    packager_blob = git("rev-parse", f"HEAD:{path}")
    unrelated_blob = git("rev-parse", "HEAD:unrelated.txt")
    monkeypatch.setattr(
        candidate_commit,
        "WINDOWS_PACKAGER_LIMITS",
        {
            "reviewed-packager-v2": {packager_blob: (100, 104)},
            "reviewed-packager-v3": {packager_blob: (100, 105)},
        },
    )
    raw = gzip.compress(
        json.dumps({path: (upstream / path).read_text().replace("100", "104")}).encode()
    )
    patch = base64.b64encode(raw).decode()
    now = int(time.time())
    clock = [now]
    monkeypatch.setattr(scheduled_windows, "time", SimpleNamespace(time=lambda: clock[0]))
    project_id, run_id = project["project_id"], new_id()
    with app.state.sessions.begin() as db:
        db.get(Project, project_id).enabled = True
        db.add(
            UpstreamRelease(
                project_id=project_id,
                github_release_id=1,
                repository="pingdotgg/t3code",
                tag="v1",
                commit_sha=head,
                discovered_at=now,
            )
        )
        db.add(
            Run(
                id=run_id,
                project_id=project_id,
                state="RUNNING",
                created_at=now,
                updated_at=now,
                spec={
                    "candidate_destination": ["binding", "owner", "mirror", 100],
                    "source_head": head,
                    "upstream_release_id": 1,
                    "translation_patch": patch,
                },
            )
        )

    fetches = []
    url = "https://github.com/pingdotgg/t3code.git"

    def runner(args, *, env, **kwargs):
        if "fetch" in args:
            fetches.append(args)
            clock[0] += prep_seconds
        return command_runner(
            [upstream.as_uri() if arg == url else arg for arg in args],
            env={**env, "GIT_ALLOW_PROTOCOL": "file"},
            **kwargs,
        )

    rebuild = scheduled_windows.upgrade_windows_patch
    rebuilt = []

    def upgrade(*args, **kwargs):
        upgraded = rebuild(*args, **kwargs)
        rebuilt.append(upgraded)
        return upgraded

    monkeypatch.setattr(scheduled_windows, "upgrade_windows_patch", upgrade)

    class Source(UpstreamReleaseSource):
        @contextmanager
        def open(self, *args, **kwargs):
            assert kwargs == {"by_sha": True, "paths": ()}
            with super().open(*args, **kwargs) as repo:
                yield repo
                candidate_sha = rebuilt[0][2]
                assert git("show", f"{candidate_sha}:{path}", cwd=repo).endswith("= 105;")
                objects = git(
                    "cat-file", "--batch-all-objects", "--batch-check=%(objectname)", cwd=repo
                )
                assert packager_blob not in objects and unrelated_blob not in objects

    github, delivery, build = Mock(), Mock(), Mock()
    github.client.return_value.network.egresses.return_value = [SimpleNamespace(proxy=None)]
    settings = app.state.settings.model_copy(
        update={
            "windows_build_repository": "owner/builds",
            "windows_build_repository_id": 101,
            "windows_build_installation_id": 4,
            "hosted_build_deadline_seconds": 3600,
        }
    )
    source = Source(
        app.state.sessions,
        github,
        settings,
        source_factory=lambda *a, **kw: GitHttpsSource(*a, **kw, runner=runner),
    )

    def stage(commit, upgraded, *, guard, **kwargs):
        guard()
        assert commit["candidate_sha"] != "b" * 40
        assert (
            commit["patch_lock"]["patch_sha256"]
            == hashlib.sha256(base64.b64decode(upgraded)).hexdigest()
        )
        return {"candidate_sha": commit["candidate_sha"], "trigger": "dispatch"}

    build.stage_patch.side_effect = stage
    monkeypatch.setattr(scheduled_windows, "WindowsBuild", lambda *args: build)
    service = scheduled_windows.ScheduledWindows(
        app.state.sessions, settings, github, delivery, source, app.state.build_service, Mock()
    )
    result = service.tick(
        run_id,
        fence=lambda db: db.get(Run, run_id),
        frozen_digest=None,
        commit={
            "github_repo_id": 100,
            "candidate_sha": "b" * 40,
            "patch_lock": {
                "source_sha": head,
                "patch_sha256": hashlib.sha256(raw).hexdigest(),
                "timestamp": now,
            },
        },
    )
    assert result == {"state": "WAITING"}
    assert len(fetches) == 1 and "--filter=blob:none" in fetches[0] and fetches[0][-1] == head
    with app.state.sessions() as db:
        checkpoint = db.get(Run, run_id).spec["windows_build"]
        assert checkpoint["expires_at"] == now + prep_seconds + 3600
        assert db.get(BuildJob, checkpoint["job_id"]).state == "RUNNING"
