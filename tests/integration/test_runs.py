import hashlib
import hmac
import io
import json
import os
import subprocess
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from l10n_platform.adapters.github.trusted_hosted_workflow import output_name
from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.application import run_service, scheduled_windows, source_workspace
from l10n_platform.application.hosted_collection import HostedCollection
from l10n_platform.application.upstream_release_source import UpstreamReleaseSource
from l10n_platform.application.windows_collection import WindowsCollection
from l10n_platform.domain.catalog import ExtractedUnit, OccurrenceInput
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.failure import UnexpectedBatches
from l10n_platform.orchestration.github_discovery import GithubReleaseDiscoverer
from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.settings import Settings
from l10n_platform.storage.models import (
    AuditEvent,
    CatalogSnapshot,
    Project,
    ProjectSchedule,
    RepositoryBinding,
    Run,
    Translation,
    UpstreamPlatformRun,
    UpstreamRelease,
    new_id,
)
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation import memory

PREFIX = "/api/admin/v1"


class FixtureExtractor:
    def __init__(self, units):
        self.units = units
        self.calls = []

    def extract(self, source_root, source_digest_value, platforms, adapter_revision="t3code-1.0.0"):
        self.calls.append((Path(source_root), list(platforms), source_digest_value))
        return self.units


def unit(source, context, key, platform="web"):
    return ExtractedUnit(
        source=source,
        context=context,
        format="plain",
        occurrences=[
            OccurrenceInput(platform=platform, path="src/locales/en.json", runtime_key=key)
        ],
    )


def git_environment():
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }


def git(*arguments, cwd):
    return subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        env=git_environment(),
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def make_mirror(tmp_path, settings, project_id, *, files=None):
    source = tmp_path / f"upstream-{new_id()}"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    for path, content in (files or {}).items():
        (source / path).write_text(content, encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = settings.workspace_root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    return mirror, head


def bind(app, project_id, head, repo_id=777001):
    with write_transaction(app.state.sessions) as db:
        db.add(
            RepositoryBinding(
                project_id=project_id,
                role="source",
                github_repo_id=repo_id,
                owner="test-owner",
                name="t3code-localization",
                url="https://github.com/test-owner/t3code-localization",
                verified_refs={"refs/heads/main": head},
                source_digest="sha256:" + "a" * 64,
                head_ref="refs/heads/main",
                head_sha=head,
            )
        )


def start(admin, project_id, pool_id):
    return admin.post(f"{PREFIX}/projects/{project_id}/runs", json={"pool_id": pool_id})


def get(admin, run_id):
    response = admin.get(f"{PREFIX}/runs/{run_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_run_extracts_translates_and_writes(app, m2, tmp_path):
    project_id = m2["project_id"]
    missing = start(m2["admin"], project_id, m2["pool"]["id"])
    assert missing.status_code == 409
    assert missing.json()["code"] == "CAPABILITY_MISSING"
    app.state.settings.extractor_source_paths = "README.md"
    config = '{"publish":{"provider":"generic","url":"https://upstream.example/feed"}}'
    mirror, head = make_mirror(
        tmp_path, app.state.settings, project_id, files={"electron-builder.json": config}
    )
    bind(app, project_id, head)
    extractor = FixtureExtractor(
        [unit("Settings", "nav", "settings"), unit("Save", "button", "save")]
    )
    app.state.runs.extractor = extractor

    response = start(m2["admin"], project_id, m2["pool"]["id"])
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["id"]
    assert [step["name"] for step in response.json()["data"]["steps"]] == [
        "EXTRACT",
        "TRANSLATE",
        "WRITE",
    ]
    assert app.state.runs.tick() == 1

    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data
    assert [step["state"] for step in data["steps"]] == ["SUCCEEDED"] * 3
    assert data["steps"][0]["result"]["units"] == 2
    assert data["steps"][0]["result"]["source_head"] == head
    detected = [
        {
            "rule": "electron-publish",
            "path": "electron-builder.json",
            "field": "publish",
            "provider": "generic",
            "url": "https://upstream.example/feed",
        }
    ]
    assert data["steps"][0]["result"]["detected_update_sources"] == detected
    assert data["steps"][1]["result"]["translated"] == 2
    assert data["steps"][2]["result"]["files"]["web"]["entries"] == 2
    root, platforms, _ = extractor.calls[0]
    assert (root / "README.md").read_text(encoding="utf-8") == "locked source\n"
    assert platforms == ["web"]
    assert (root / "electron-builder.json").read_text() == config
    generated = app.state.settings.workspace_root / project_id / "generated" / "web"
    assert (generated / "locales" / "zh-CN.json").is_file()
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Translation)) == 2
        assert db.get(Run, run_id).spec["detected_update_sources"] == detected


def test_unexpected_run_error_records_safe_diagnostic(app, m2, tmp_path, monkeypatch):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head)
    app.state.runs.extractor = FixtureExtractor([unit("Save", "button", "save")])

    def crash(*args, **kwargs):
        raise ValueError("secret-provider-response")

    monkeypatch.setattr(app.state.runs.translation_service.executor, "run", crash)
    run_id = start(m2["admin"], project_id, m2["pool"]["id"]).json()["data"]["id"]
    assert app.state.runs.tick() == 1
    assert get(m2["admin"], run_id)["error_code"] == "INTERNAL_ERROR"
    with app.state.sessions() as db:
        event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.target == run_id, AuditEvent.event == "LOCALIZATION_RUN_FAILED"
            )
        )
        assert event.redacted_json["step"] == "TRANSLATE"
        details = event.redacted_json["diagnostic"]
        assert details["type"] == "ValueError"
        assert any(frame["call"] == "translate" for frame in details["frames"])
        assert "secret-provider-response" not in json.dumps(event.redacted_json)
        from l10n_platform.storage.models import TranslationJob

        assert (
            db.scalar(select(TranslationJob).where(TranslationJob.run_id == run_id)).state
            == "FAILED"
        )


@pytest.mark.parametrize("batched", [False, True])
def test_diagnostic_exception_does_not_block_failed_run(app, m2, tmp_path, monkeypatch, batched):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head)
    app.state.runs.extractor = FixtureExtractor([unit("Save", "button", "save")])

    def crash(*args, **kwargs):
        raise RuntimeError("private diagnostic payload")

    def fail_translation(*args, **kwargs):
        error = OSError([], "private provider payload")
        if batched:
            raise UnexpectedBatches(1, [(1, error)]) from error
        raise error

    if batched:
        monkeypatch.setattr(UnexpectedBatches, "diagnostic", crash)
    else:
        monkeypatch.setattr(run_service, "safe_failure", crash)
    monkeypatch.setattr(app.state.runs.translation_service.executor, "run", fail_translation)
    run_id = start(m2["admin"], project_id, m2["pool"]["id"]).json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert (data["state"], data["error_code"]) == ("FAILED", "INTERNAL_ERROR")
    step = next(step for step in data["steps"] if step["name"] == "TRANSLATE")
    assert (step["state"], step["error_code"]) == ("FAILED", "INTERNAL_ERROR")
    with app.state.sessions() as db:
        event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.target == run_id, AuditEvent.event == "LOCALIZATION_RUN_FAILED"
            )
        )
        assert event.redacted_json == {
            "code": "INTERNAL_ERROR",
            "state": "FAILED",
            "step": "TRANSLATE",
            "diagnostic": {"type": "INTERNAL_ERROR", "message": "Failure diagnostic unavailable"},
        }


@pytest.mark.parametrize(
    "moved_tag,full_website",
    [(False, None), (True, None), (False, "windows"), (False, "linux"), (False, "web")],
)
def test_scheduler_queues_the_locked_release_for_translation(
    app, m2, tmp_path, moved_tag, full_website, monkeypatch, client
):
    project_id = m2["project_id"]
    mirror, previous = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, previous)
    upstream = tmp_path / "release-upstream"
    subprocess.run(["git", "clone", str(mirror), str(upstream)], check=True, capture_output=True)
    (upstream / "README.md").write_text("new release source", encoding="utf-8")
    catalog = "apps/web/src/i18n/translations/en.json"
    (upstream / catalog).parent.mkdir(parents=True)
    (upstream / catalog).write_text('{"aaaaaaaa":"Settings"}', encoding="utf-8")
    git("add", ".", cwd=upstream)
    git("commit", "-m", "new release", cwd=upstream)
    locked = git("rev-parse", "HEAD", cwd=upstream)
    git("tag", "-a", "v2", "-m", "v2", previous if moved_tag else locked, cwd=upstream)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.enabled = True
        if full_website:
            project.platforms = [full_website]
            project.page_visibility = "public"
    if full_website:
        settings = app.state.settings
        if full_website in {"linux", "web"}:
            from l10n_platform.release.service import initialize_signing_key

            initialize_signing_key(settings.signing_key_file)
        settings.windows_build_repository = "fixture/builds"
        settings.windows_build_repository_id = 1000
        settings.windows_build_installation_id = 41
        settings.github_webhook_secret = SecretStr("fixture-release-webhook")
        settings.web_autodeploy_project_id = project_id
    response = m2["admin"].post(
        f"{PREFIX}/projects/{project_id}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={
            "schema_version": 1,
            "content": {
                "enabled": True,
                "localization_pool_id": m2["pool"]["id"],
                "build_execution": "cloud" if full_website else "local",
                "release_publish_mode": "manual" if full_website == "web" else "automatic",
            },
        },
    )
    assert response.status_code == 201, response.text

    def github_response(method, url):
        if url.endswith("/releases/latest"):
            return httpx.Response(
                200, json={"id": 201, "tag_name": "v2", "draft": False, "prerelease": False}
            )
        assert url.endswith("/commits/refs%2Ftags%2Fv2")
        return httpx.Response(200, json={"sha": locked})

    egress = SimpleNamespace(
        egresses=lambda: [SimpleNamespace(proxy=None)], request=github_response
    )
    github = SimpleNamespace(
        network_snapshot=lambda db, identity: {},
        client=lambda snapshot: SimpleNamespace(
            network=egress, base_url=app.state.settings.github_api_base_url
        ),
    )

    def local_runner(args, **kwargs):
        args = [
            str(upstream) if item == "https://github.com/pingdotgg/t3code.git" else item
            for item in args
        ]
        return command_runner(args, **{**kwargs, "env": git_environment()})

    app.state.runs.release_source = UpstreamReleaseSource(
        app.state.sessions,
        github,
        app.state.settings,
        source_factory=lambda *args, **kwargs: GitHttpsSource(*args, **kwargs, runner=local_runner),
    )
    entry = ExtractedUnit(
        source="Settings",
        context="nav",
        format="plain",
        occurrences=[
            OccurrenceInput(platform=full_website or "web", path=catalog, runtime_key="aaaaaaaa")
        ],
    )
    extractor = FixtureExtractor([entry])
    app.state.runs.extractor = extractor
    release = {
        "github_release_id": 201,
        "repository": "pingdotgg/t3code",
        "tag": "v2",
        "commit_sha": locked,
    }
    runs = app.state.runs
    if full_website:
        # Exercise the pre-existing single-platform build/publish steps used by
        # persisted runs. Shared parent/child dispatch is exercised separately.
        enqueue = runs.enqueue

        def enqueue_legacy(db, actor, project_id, pool_id, *, upstream_release, **_):
            return enqueue(
                db,
                actor,
                project_id,
                pool_id,
                upstream_release=upstream_release,
                platform=full_website,
            )

        runs = SimpleNamespace(enqueue=enqueue_legacy)
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        GithubReleaseDiscoverer(app.state.sessions, github)
        if full_website
        else SimpleNamespace(discover=lambda identity: {"state": "FOUND", "release": release}),
        runs=runs,
    )
    now = int(time.time())
    if full_website:
        # Use the wall clock used by the webhook. Without POST the periodic
        # worker must not claim this project during the acceptance test.
        periodic_due = now + 3600
        with write_transaction(app.state.sessions) as db:
            db.add(ProjectSchedule(project_id=project_id, next_discovery_at=periodic_due))
        assert scheduler.tick(now=now) == 0
        with app.state.sessions() as db:
            assert db.get(UpstreamRelease, (project_id, 201)) is None
        body = b'{"action":"published","repository":{"full_name":"pingdotgg/t3code"}}'
        signature = hmac.digest(b"fixture-release-webhook", body, "sha256").hex()
        assert (
            client.post(
                "/api/webhooks/github",
                content=body,
                headers={"X-GitHub-Event": "release", "X-Hub-Signature-256": f"sha256={signature}"},
            ).status_code
            == 204
        )
        with app.state.sessions() as db:
            awakened_at = db.get(ProjectSchedule, project_id).next_discovery_at
        assert now <= awakened_at < periodic_due
        now = awakened_at
    assert scheduler.tick(now=now) == 1
    assert scheduler.tick(now=now + 900) == 1
    with app.state.sessions() as db:
        selected = db.get(UpstreamRelease, (project_id, 201))
        run_id = selected.localization_run_id
        assert db.get(Run, run_id).spec["source_head"] == locked
        assert db.scalar(select(func.count()).select_from(Run)) == 1
    delivery_calls = []

    def delivery(project, identity, repo, candidate, guard):
        guard()
        assert project == project_id and identity == run_id
        assert git("rev-parse", f"{candidate}^", cwd=repo) == locked
        data = json.loads(
            git("show", f"{candidate}:{catalog.replace('en.json', 'zh.json')}", cwd=repo)
        )
        delivery_calls.append(data)
        return {"candidate_ref": f"refs/heads/l10nflow/candidate/{identity}", "github_repo_id": 999}

    def push(*args):
        return {
            **delivery(*args),
            "_delivery_destination": ["binding", "fixture", "mirror", 999, "url", "connection", 41],
        }

    app.state.runs.candidate_delivery = SimpleNamespace(
        push=push, authorize_receipt=lambda db, project, destination: None
    )
    payload = b"unattended Windows test bytes"
    if full_website == "linux":
        payload = b"\x7fELF\x02\x01\x01\x00AI\x02" + b"\x00" * 7 + b"\x3e\x00"
    if full_website == "web":
        web = io.BytesIO()
        with zipfile.ZipFile(web, "w") as archive:
            archive.writestr("index.html", "<html>Web release</html>")
        payload = web.getvalue()
    if full_website:
        from l10n_platform.application.candidate_commit import write_candidate

        class FixtureWindowsBuild:
            def __init__(self, client, settings, target, collection, *, platform="windows"):
                self.collection = collection
                self.platform = platform

            def submit(
                self,
                repo,
                head,
                catalogs,
                timestamp,
                *,
                version,
                run_id,
                source_ids,
                guard,
                explicit_dispatch,
                candidate_policy,
            ):
                guard()
                candidate = write_candidate(
                    repo, head, catalogs, timestamp, windows_version=version
                )
                return {
                    "candidate_sha": candidate,
                    "candidate_ref": f"refs/heads/l10nflow/candidate/{run_id}",
                    "workflow_id": None,
                    "installer_version": version,
                    **({"trigger": "dispatch"} if self.platform != "windows" else {}),
                }

            def prepare_dispatch(self, source_ids, guard):
                guard()
                return {
                    "ref": "trusted",
                    "workflow_sha": "a" * 40,
                    "workflow_id": 8,
                    "dispatch_id": "b" * 32,
                }

            def dispatch(self, submitted, plan, source_ids, guard, *, authorize_send, rejected):
                guard()
                authorize_send()
                guard()

            def collect(self, submitted, *, job_id, source_ids, guard, authorize, begin_collection):
                plan = submitted.get("dispatch_plan")
                if plan is None and submitted["workflow_id"] is None:
                    return {"state": "WAITING", "workflow_id": 8}
                bundle = io.BytesIO()
                version = submitted["installer_version"]
                with zipfile.ZipFile(bundle, "w") as archive:
                    archive.writestr(output_name(full_website, version), payload)
                raw = bundle.getvalue()
                receipt = {
                    "state": "READY",
                    "actions_run_id": 5,
                    "artifact_id": 9,
                    "candidate_sha": submitted["candidate_sha"],
                    "archive_size": len(raw),
                    "archive_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                    **({key: plan[key] for key in ("dispatch_id", "workflow_sha")} if plan else {}),
                }
                actions = SimpleNamespace(
                    reconcile=lambda ref, sha: receipt,
                    download=lambda receipt, path, **options: path.write_bytes(raw),
                )
                return self.collection.collect(
                    actions,
                    job_id=job_id,
                    ref=submitted["candidate_ref"],
                    candidate_sha=submitted["candidate_sha"],
                    version=version,
                    guard=guard,
                    authorize=authorize,
                )

        monkeypatch.setattr(scheduled_windows, "WindowsBuild", FixtureWindowsBuild)
        builds = app.state.build_service
        service = scheduled_windows.ScheduledWindows(
            app.state.sessions,
            app.state.settings,
            github,
            app.state.runs.candidate_delivery,
            app.state.runs.release_source,
            builds,
            WindowsCollection(
                builds,
                tmp_path,
                verify_binary=lambda path, version, **kw: path.read_bytes() == payload,
            )
            if full_website == "windows"
            else HostedCollection(builds, tmp_path, full_website),
            platform=full_website,
        )
        if full_website == "windows":
            app.state.runs.scheduled_windows = service
        else:
            target = scheduled_windows.WindowsBuildRepository("fixture", "builds", 1000, 41)

            def resolve(*args, **kwargs):
                with write_transaction(app.state.sessions) as db:
                    project = db.get(Project, project_id)
                    project.legacy_build_repositories = {
                        **(project.legacy_build_repositories or {}),
                        full_website: {
                            "owner": target.owner,
                            "name": target.name,
                            "repository_id": target.repository_id,
                            "installation_id": target.installation_id,
                            "installation_verified": True,
                        },
                    }
                return target

            monkeypatch.setattr(service.provisioner, "resolve", resolve)
            app.state.runs.hosted_builds[full_website] = service
            app.state.runs.deploy_service = app.state.deploy_service
    write = app.state.runs._write
    accepted_before_head_change = {}

    def change_head_then_write(identity, spec, token):
        with write_transaction(app.state.sessions) as db:
            accepted = db.get(Run, identity).spec["accepted_inputs"]
            assert accepted["policy"]["validator"]
            for unit_id, approved in accepted["texts"].items():
                accepted_before_head_change[unit_id] = approved
                memory.append_and_promote(
                    db,
                    project_id,
                    unit_id,
                    "zh-CN",
                    "后续生产的独立译文",
                    origin="model",
                    glossary_revision="other-policy",
                    model_ref=None,
                    request_id=None,
                    expected_head=memory.head_version(db, project_id, unit_id, "zh-CN"),
                )
        return write(identity, spec, token)

    monkeypatch.setattr(app.state.runs, "_write", change_head_then_write)
    assert app.state.runs.tick() == 1
    if full_website:
        # Advance persisted retry deadlines rather than sleeping for the fake runner.
        for _ in range(2):
            with write_transaction(app.state.sessions) as db:
                db.get(Run, run_id).next_retry_at = 0
            assert app.state.runs.tick() == 1
        if full_website == "web":
            waiting = get(m2["admin"], run_id)
            assert waiting["error_code"] == "WEB_APPROVAL_PENDING"
            assert not (app.state.settings.deploy_root / project_id / "current").exists()
            pending = next(step["result"] for step in waiting["steps"] if step["name"] == "PUBLISH")
            response = m2["admin"].post(
                f"{PREFIX}/projects/{project_id}/releases/{pending['version']}/publish",
                json={"artifact_ids": [pending["artifact_id"]]},
            )
            assert response.status_code == 200, response.text
            with write_transaction(app.state.sessions) as db:
                db.get(Run, run_id).next_retry_at = 0
            assert app.state.runs.tick() == 1
            assert (
                app.state.settings.deploy_root / project_id / "current/index.html"
            ).read_text() == "<html>Web release</html>"
        page = client.get("/api/public/v1/projects/t3code")
        assert page.status_code == 200, page.text
        (record,) = page.json()["data"]["current_releases"]
        if full_website == "linux":
            download_files = [item for item in record["files"] if item["kind"] != "update_feed"]
            directory = "/api/public/v1/projects/t3code/updates/linux/"
            feed = client.get(directory + "linux.json")
            assert feed.status_code == 200, feed.text
            assert feed.json()["sha256"] == hashlib.sha256(payload).hexdigest()
            electron_feed = client.get(directory + "latest-linux.yml")
            assert electron_feed.status_code == 200, electron_feed.text
            assert f"version: {record['version']}\n" in electron_feed.text
            (file,) = download_files
        else:
            (file,) = record["files"]
        assert file["sha256"] == hashlib.sha256(payload).hexdigest()
        assert client.get(file["url"]).content == payload
        if full_website in {"linux", "web"}:
            arch = "any" if full_website == "web" else "x64"
            channel = client.get(
                f"/api/public/v1/projects/t3code/channels/{full_website}/{arch}/stable.json"
            )
            assert channel.status_code == 200, channel.text
            signed = channel.json()["signed"]
            assert signed["release"]["version"] == record["version"]
            expected_kind = "web_bundle" if full_website == "web" else "installer"
            artifact_entry = next(
                item for item in signed["artifacts"] if item["kind"] == expected_kind
            )
            assert artifact_entry["sha256"] == hashlib.sha256(payload).hexdigest()
    result = get(m2["admin"], run_id)
    if moved_tag:
        assert result["error_code"] == "SOURCE_CONFLICT", result
        assert extractor.calls == []
        assert delivery_calls == []
    else:
        assert result["state"] == "SUCCEEDED", (result["error_code"], result["steps"])
        assert result["steps"][1]["result"]["translated"] == 1
        output = result["steps"][3]["result"]
        assert output["source_head"] == locked
        assert len(output["candidate_sha"]) == 40
        assert output["candidate_ref"] == f"refs/heads/l10nflow/candidate/{run_id}"
        with app.state.sessions() as db:
            run = db.get(Run, run_id)
            assert len(accepted_before_head_change) == 1
            assert run.spec["frozen_catalogs"][catalog] == {
                "aaaaaaaa": next(iter(accepted_before_head_change.values()))
            }
            assert delivery_calls == [run.spec["frozen_catalogs"][catalog]]
            assert "accepted_inputs" not in result["steps"][1]["result"]
            assert "frozen_catalogs" not in result
        extracted = extractor.calls[0][0]
        assert json.loads((extracted / catalog).read_text()) == {"aaaaaaaa": "Settings"}
        assert not (extracted / "README.md").exists()


@pytest.mark.parametrize("execution", [None, "local"])
def test_scheduled_run_pins_selected_build_execution(app, m2, execution):
    pid = m2["project_id"]
    pool = m2["pool"]["id"]
    head = "a" * 40
    bind(app, pid, head)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, pid)
        project.platforms = ["windows", "android"]
        project.enabled = True
    config = {"enabled": True, "localization_pool_id": pool}
    if execution:
        config["build_execution"] = execution
    response = m2["admin"].post(
        f"{PREFIX}/projects/{pid}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": config},
    )
    assert response.status_code == 201, response.text
    release = {
        "github_release_id": 201,
        "repository": "pingdotgg/t3code",
        "tag": "v2",
        "commit_sha": head,
    }
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        SimpleNamespace(discover=lambda identity: {"state": "FOUND", "release": release}),
        runs=app.state.runs,
    )
    assert scheduler.tick(now=1000) == 1
    with app.state.sessions() as db:
        (run,) = db.scalars(select(Run)).all()
        assert run.spec["build_execution"] == (execution or "cloud")
        assert run.spec["platforms"] == ["windows", "android"]
        assert run.spec["steps"][:4] == ["EXTRACT", "TRANSLATE", "WRITE", "COMMIT"]
        assert all("BUILD" not in step for step in run.spec["steps"])
        assert {(row.platform, row.run_id) for row in db.scalars(select(UpstreamPlatformRun))} == {
            ("windows", run.id),
            ("android", run.id),
        }


def enable_localization(app, m2, head, platforms, **policy):
    pid = m2["project_id"]
    bind(app, pid, head)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, pid)
        project.enabled = True
        project.platforms = platforms
    response = m2["admin"].post(
        f"{PREFIX}/projects/{pid}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={
            "schema_version": 1,
            "content": {"enabled": True, "localization_pool_id": m2["pool"]["id"], **policy},
        },
    )
    assert response.status_code == 201, response.text
    return pid


@pytest.fixture
def shared_release(app, m2, tmp_path, monkeypatch):
    def prepare(platforms, *, include_updaters=False):
        upstream = tmp_path / "shared-upstream"
        upstream.mkdir()
        git("init", "-b", "main", cwd=upstream)
        (upstream / "README.md").write_text("locked source\n", encoding="utf-8")
        homepage = "https://github.com/example/upstream"
        desktop = {
            "homepage": homepage,
            "publish": {"provider": "github", "owner": "example", "repo": "upstream"},
        }
        mobile = {"expo": {"updates": {"enabled": True, "url": "https://u.expo.dev/demo"}}}
        if include_updaters:
            (upstream / "electron-builder.json").write_text(json.dumps(desktop), encoding="utf-8")
            (upstream / "app.json").write_text(json.dumps(mobile), encoding="utf-8")
        paths = {}
        units = []
        for platform, app_name, key in (
            ("windows", "desktop", "aaaaaaaa"),
            ("android", "mobile", "bbbbbbbb"),
        ):
            if platform not in platforms:
                continue
            path = f"apps/{app_name}/src/i18n/translations/en.json"
            paths[path] = {key: "中文：Settings"}
            (upstream / path).parent.mkdir(parents=True)
            (upstream / path).write_text(json.dumps({key: "Settings"}), encoding="utf-8")
            units.append(
                ExtractedUnit(
                    source="Settings",
                    context="shared menu",
                    format="plain",
                    occurrences=[OccurrenceInput(platform=platform, path=path, runtime_key=key)],
                )
            )
        git("add", ".", cwd=upstream)
        git("commit", "-m", "shared source", cwd=upstream)
        head = git("rev-parse", "HEAD", cwd=upstream)
        mirror = tmp_path / "shared-upstream.git"
        git("clone", "--bare", str(upstream), str(mirror), cwd=tmp_path)
        pid = enable_localization(app, m2, head, platforms, build_execution="local")
        if include_updaters:
            with write_transaction(app.state.sessions) as db:
                project = db.get(Project, pid)
                project.page_visibility = "public"
                slug = project.slug
            monkeypatch.setattr(app.state.settings, "public_base_url", "https://updates.example")
        release = dict(
            github_release_id=201, repository="pingdotgg/t3code", tag="v2", commit_sha=head
        )
        discover = Mock(return_value={"state": "FOUND", "release": release})
        runs = app.state.runs
        scheduler = Scheduler(
            app.state.sessions, app.state.settings, SimpleNamespace(discover=discover), runs=runs
        )

        @contextmanager
        def open_source(project_id, release_id, sha, guard):
            assert (project_id, release_id, sha) == (pid, 201, head)
            guard()
            yield mirror

        def push(project_id, run_id, repo, candidate, guard):
            guard()
            assert project_id == pid
            assert git("rev-parse", f"{candidate}^", cwd=repo) == head
            for path, expected in paths.items():
                rendered = path.replace("en.json", "zh.json")
                assert json.loads(git("show", f"{candidate}:{rendered}", cwd=repo)) == expected
            if include_updaters:
                candidate_desktop = json.loads(
                    git("show", f"{candidate}:electron-builder.json", cwd=repo)
                )
                assert candidate_desktop["homepage"] == homepage
                if "windows" in platforms:
                    feed = f"https://updates.example/api/public/v1/projects/{slug}/updates/windows"
                    assert candidate_desktop["publish"] == {"provider": "generic", "url": feed}
                else:
                    assert candidate_desktop == desktop
                candidate_mobile = json.loads(git("show", f"{candidate}:app.json", cwd=repo))
                assert candidate_mobile["expo"]["updates"] == {
                    "enabled": False,
                    "url": "https://u.expo.dev/demo",
                }
            return {
                "candidate_ref": f"refs/heads/l10nflow/candidate/{run_id}",
                "github_repo_id": 999,
                "_delivery_destination": [
                    "binding",
                    "fixture",
                    "mirror",
                    999,
                    "url",
                    "connection",
                    41,
                ],
            }

        extractor = FixtureExtractor(units)
        translate = Mock(wraps=runs.translation_service.translate)
        freeze = Mock(wraps=runs.translation_service.freeze_candidate_catalogs)
        monkeypatch.setattr(runs.translation_service, "translate", translate)
        monkeypatch.setattr(runs.translation_service, "freeze_candidate_catalogs", freeze)
        monkeypatch.setattr(app.state.settings, "extractor_source_paths", "README.md")
        runs.extractor = extractor
        runs.release_source = SimpleNamespace(open=open_source)
        runs.candidate_delivery = SimpleNamespace(
            push=Mock(side_effect=push), authorize_receipt=Mock()
        )
        return SimpleNamespace(
            runs=runs,
            scheduler=scheduler,
            release=release,
            pid=pid,
            head=head,
            paths=paths,
            extractor=extractor,
            translate=translate,
            freeze=freeze,
        )

    return prepare


@pytest.mark.parametrize("platforms", [["android"], ["windows", "android"]])
def test_scheduled_localization_shares_one_candidate(app, m2, shared_release, platforms):
    fixture = shared_release(platforms, include_updaters=True)
    for now in (1000, 1900):
        assert fixture.scheduler.tick(now=now) == 1
    with app.state.sessions() as db:
        (parent,) = db.scalars(select(Run)).all()
        parent_id = parent.id
        assert parent.spec["platforms"] == platforms
        assert {(row.platform, row.run_id) for row in db.scalars(select(UpstreamPlatformRun))} == {
            (platform, parent_id) for platform in platforms
        }
    ((run_id, token),) = fixture.runs.claim(1)
    assert run_id == parent_id
    fixture.runs.execute(run_id, token)
    result = get(m2["admin"], run_id)
    assert result["state"] == "SUCCEEDED", result
    steps = result["steps"]
    assert [step["name"] for step in steps][:4] == ["EXTRACT", "TRANSLATE", "WRITE", "COMMIT"]
    assert [step["state"] for step in steps[:4]] == ["SUCCEEDED"] * 4
    assert steps[0]["result"]["units"] == 1
    assert steps[1]["result"]["translated"] == 1
    assert steps[2]["result"]["entries"] == len(platforms)
    assert steps[3]["result"]["source_head"] == fixture.head
    ((root, extracted_platforms, _),) = fixture.extractor.calls
    assert extracted_platforms == platforms
    assert all((root / path).is_file() for path in fixture.paths)
    fixture.translate.assert_called_once()
    fixture.freeze.assert_called_once()
    fixture.runs.candidate_delivery.push.assert_called_once()
    (item,) = json.loads(m2["fake"].bodies[-1]["messages"][1]["content"])["items"]
    assert item["source"] == "Settings"
    with app.state.sessions() as db:
        assert db.get(Run, run_id).spec["frozen_catalogs"] == fixture.paths
        assert db.scalar(select(func.count()).select_from(Translation)) == 1
        run_ids = set(db.scalars(select(Run.id)))
    fixture.release["github_release_id"] = 202
    assert fixture.scheduler.tick(now=2800) == 1
    with app.state.sessions() as db:
        assert set(db.scalars(select(Run.id))) == run_ids
        assert db.get(UpstreamRelease, (fixture.pid, 202)).localization_run_id is None


def test_shared_commit_recovers_without_redispatch_and_build_failures_are_isolated(
    app, m2, shared_release, monkeypatch
):
    fixture = shared_release(["windows", "android"])
    runs = fixture.runs
    assert fixture.scheduler.tick(now=1000) == 1
    ((parent_id, token),) = runs.claim(1)

    # Expire the worker immediately after the COMMIT receipt and its platform
    # dispatches have been persisted, before the parent can finish.
    with monkeypatch.context() as patch:
        patch.setattr(runs, "_complete_run", Mock(side_effect=run_service.LeaseLost))
        with pytest.raises(run_service.LeaseLost):
            runs.execute(parent_id, token)
    parent = get(m2["admin"], parent_id)
    assert parent["state"] == "RUNNING"
    steps = {step["name"]: step for step in parent["steps"]}
    assert steps["COMMIT"]["state"] == "SUCCEEDED"
    candidate = steps["COMMIT"]["result"]["candidate_sha"]
    frozen_digest = steps["WRITE"]["result"]["digest"]
    assert candidate != fixture.head
    with write_transaction(app.state.sessions) as db:
        children = {row.platform: row.run_id for row in db.scalars(select(UpstreamPlatformRun))}
        assert set(children) == {"windows", "android"}
        assert len({parent_id, *children.values()}) == 3
        db.get(Run, parent_id).lease_expires_at = 0

    def preview(platform, run_id, *, fence, frozen_digest):
        with app.state.sessions() as db:
            run = fence(db)
            assert run.id == children[platform]
            assert run.spec["source_head"] == candidate
        return {"state": "FAILED" if platform == "windows" else "VERIFIED"}

    build = Mock(side_effect=preview)
    restarted = run_service.RunService(
        app.state.sessions,
        None,
        app.state.settings,
        extractor=fixture.extractor,
        translation_service=runs.translation_service,
        release_source=runs.release_source,
        candidate_delivery=runs.candidate_delivery,
        preview_build=SimpleNamespace(tick=build),
    )
    assert restarted.tick() == 3
    assert get(m2["admin"], parent_id)["state"] == "SUCCEEDED"
    for platform, expected_step, expected_state, error in (
        ("windows", "WINDOWS_LOCAL_BUILD", "FAILED", "BUILD_INVALID"),
        ("android", "ANDROID_BUILD", "SUCCEEDED", None),
    ):
        child = get(m2["admin"], children[platform])
        assert child["scheduled_platform"] == platform
        assert (child["state"], child["error_code"]) == (expected_state, error)
        assert [step["name"] for step in child["steps"]] == [expected_step]
    assert {(call.args, call.kwargs["frozen_digest"]) for call in build.call_args_list} == {
        ((platform, identity), frozen_digest) for platform, identity in children.items()
    }
    assert build.call_count == 2
    assert len(fixture.extractor.calls) == 1
    fixture.translate.assert_called_once()
    fixture.freeze.assert_called_once()
    runs.candidate_delivery.push.assert_called_once()
    assert fixture.scheduler.tick(now=1900) == 1
    with app.state.sessions() as db:
        assert set(db.scalars(select(Run.id))) == {parent_id, *children.values()}
        assert db.get(UpstreamRelease, (fixture.pid, 201)).localization_run_id == parent_id
        assert {
            row.platform: row.run_id for row in db.scalars(select(UpstreamPlatformRun))
        } == children


@pytest.mark.parametrize("first_probe", [False, True], ids=["legacy-dispatch", "first-probe"])
def test_scheduler_only_queues_missing_platform_after_legacy_dispatch(app, m2, first_probe):
    head = "a" * 40
    pid = enable_localization(app, m2, head, ["web", "android"])
    legacy_release = dict(
        github_release_id=201,
        repository="pingdotgg/t3code",
        tag="v2",
        commit_sha=head,
    )
    selected_id = -1 if first_probe else 201
    with write_transaction(app.state.sessions) as db:
        legacy_run = Run(
            project_id=pid,
            state="SUCCEEDED",
            created_at=1,
            updated_at=1,
            spec={"scheduled_platform": "web", "platforms": ["web"]},
        )
        db.add(legacy_run)
        db.flush()
        legacy_id = legacy_run.id
        db.add(
            UpstreamRelease(
                project_id=pid,
                discovered_at=1,
                localization_run_id=legacy_id,
                **legacy_release,
            )
        )
        db.flush()
        db.add(
            UpstreamPlatformRun(
                project_id=pid,
                github_release_id=201,
                platform="web",
                run_id=legacy_id,
            )
        )
        if first_probe:
            probe = {**legacy_release, "github_release_id": selected_id}
            db.get(Project, pid).onboarding = {"initial_release": probe, "public_builds": False}
            db.add(UpstreamRelease(project_id=pid, discovered_at=2, **probe))
    discover = Mock(return_value={"state": "NO_CHANGE"})
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        SimpleNamespace(discover=discover),
        runs=app.state.runs,
    )
    assert scheduler.tick(now=1000) == 1
    if first_probe:
        discover.assert_not_called()
    else:
        discover.assert_called_once_with(pid)
    with app.state.sessions() as db:
        assert db.get(UpstreamPlatformRun, (pid, selected_id, "web")).run_id == legacy_id
        android_id = db.get(UpstreamPlatformRun, (pid, selected_id, "android")).run_id
        android = db.get(Run, android_id)
        assert android.id != legacy_id
        assert android.spec["platforms"] == ["android"]
        assert android.spec["source_head"] == head
        assert android.spec["steps"][:4] == ["EXTRACT", "TRANSLATE", "WRITE", "COMMIT"]
        if first_probe:
            assert android.spec["steps"][4:] == ["PUBLISH_CATALOG"]
        assert db.get(UpstreamRelease, (pid, 201)).localization_run_id == legacy_id
    discover.reset_mock()
    assert scheduler.tick(now=1900) == 1
    discover.assert_called_once_with(pid)
    with app.state.sessions() as db:
        assert set(db.scalars(select(Run.id))) == {legacy_id, android_id}


def test_legacy_platform_runs_isolate_missing_windows_catalog(app, m2, tmp_path):
    from l10n_platform.translation.extractor import ExtractorBridge

    pid = m2["project_id"]
    pool = m2["pool"]["id"]
    mirror, _ = make_mirror(tmp_path, app.state.settings, pid)
    upstream = tmp_path / "android-upstream"
    git("clone", str(mirror), str(upstream), cwd=tmp_path)
    for platform in ("web", "mobile"):
        path = upstream / f"apps/{platform}/src/i18n/translations/en.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"aaaaaaaa":"Settings"}')
    git("add", ".", cwd=upstream)
    git("commit", "-m", "Release without the desktop catalog", cwd=upstream)
    head = git("rev-parse", "HEAD", cwd=upstream)
    release_mirror = tmp_path / "android-release.git"
    git("clone", "--bare", str(upstream), str(release_mirror), cwd=tmp_path)
    bind(app, pid, head)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, pid)
        project.platforms = ["windows", "android"]
        project.enabled = True
    response = m2["admin"].post(
        f"{PREFIX}/projects/{pid}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={
            "schema_version": 1,
            "content": {
                "enabled": True,
                "localization_pool_id": pool,
                "build_execution": "local",
            },
        },
    )
    assert response.status_code == 201, response.text

    @contextmanager
    def open_source(project_id, release_id, sha, guard):
        assert (project_id, release_id, sha) == (pid, 201, head)
        guard()
        yield release_mirror

    app.state.runs.release_source = SimpleNamespace(open=open_source)
    app.state.runs.candidate_delivery = SimpleNamespace(
        push=lambda project_id, run_id, repo, candidate, guard: {"candidate_sha": candidate},
        authorize_receipt=lambda *args, **kwargs: None,
    )
    app.state.runs.extractor = ExtractorBridge(
        Path(__file__).resolve().parents[2] / "adapters/extractor/extractor.v1.mjs"
    )
    builds = []

    def preview(platform, run_id, *, fence, frozen_digest):
        with app.state.sessions() as db:
            run = fence(db)
            assert set(run.spec["frozen_catalogs"]) == {"apps/mobile/src/i18n/translations/en.json"}
            assert run.spec["source_head"] == head
        builds.append((platform, run_id))
        return {"state": "VERIFIED"}

    app.state.runs.preview_build = SimpleNamespace(tick=preview)
    release = {
        "github_release_id": 201,
        "repository": "pingdotgg/t3code",
        "tag": "v2",
        "commit_sha": head,
    }
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        SimpleNamespace(discover=lambda _: {"state": "FOUND", "release": release}),
        runs=app.state.runs,
    )
    with write_transaction(app.state.sessions) as db:
        selected = UpstreamRelease(project_id=pid, discovered_at=900, **release)
        db.add(selected)
        for platform in ("windows", "android"):
            run = app.state.runs.enqueue(
                db,
                SimpleNamespace(id="scheduler"),
                pid,
                pool,
                upstream_release=selected,
                platform=platform,
            )
            db.add(
                UpstreamPlatformRun(
                    project_id=pid,
                    github_release_id=201,
                    platform=platform,
                    run_id=run.id,
                )
            )
    assert scheduler.tick(now=1000) == 1
    assert app.state.runs.tick() == 2
    with app.state.sessions() as db:
        windows_id = db.get(UpstreamPlatformRun, (pid, 201, "windows")).run_id
        android_id = db.get(UpstreamPlatformRun, (pid, 201, "android")).run_id
    windows = get(m2["admin"], windows_id)
    android = get(m2["admin"], android_id)
    assert windows["scheduled_platform"] == "windows"
    assert windows["error_code"] == "SOURCE_CATALOG_UNAVAILABLE"
    assert android["state"] == "SUCCEEDED", android
    assert android["scheduled_platform"] == "android"
    assert builds == [("android", android_id)]
    release["github_release_id"] = 202
    assert scheduler.tick(now=1900) == 1
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Run)) == 2


def test_shared_localization_isolates_missing_windows_catalog(app, m2, tmp_path):
    from l10n_platform.translation.extractor import ExtractorBridge

    pid, pool = m2["project_id"], m2["pool"]["id"]
    mirror, base = make_mirror(tmp_path, app.state.settings, pid)
    bind(app, pid, base)
    upstream = tmp_path / "shared-missing-windows-upstream"
    git("clone", str(mirror), str(upstream), cwd=tmp_path)
    (upstream / "apps/mobile/src/i18n/translations").mkdir(parents=True)
    (upstream / "apps/mobile/src/i18n/translations/en.json").write_text(
        '{"aaaaaaaa":"Settings"}', encoding="utf-8"
    )
    git("add", ".", cwd=upstream)
    git("commit", "-m", "android only", cwd=upstream)
    head = git("rev-parse", "HEAD", cwd=upstream)
    release_mirror = tmp_path / "shared-missing-windows-mirror.git"
    git("clone", "--bare", str(upstream), str(release_mirror), cwd=tmp_path)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, pid)
        project.enabled = True
        project.platforms = ["windows", "android"]
    response = m2["admin"].post(
        f"{PREFIX}/projects/{pid}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={
            "schema_version": 1,
            "content": {
                "enabled": True,
                "localization_pool_id": pool,
                "build_execution": "local",
            },
        },
    )
    assert response.status_code == 201, response.text

    @contextmanager
    def open_source(project_id, release_id, sha, guard):
        assert (project_id, release_id, sha) == (pid, 301, head)
        guard()
        yield release_mirror

    app.state.runs.release_source = SimpleNamespace(open=open_source)
    app.state.runs.candidate_delivery = SimpleNamespace(
        push=lambda project_id, run_id, repo, candidate, guard: {"candidate_sha": candidate},
        authorize_receipt=lambda *args, **kwargs: None,
    )
    app.state.runs.extractor = ExtractorBridge(
        Path(__file__).resolve().parents[2] / "adapters/extractor/extractor.v1.mjs"
    )
    builds = []

    def preview(platform, run_id, *, fence, frozen_digest):
        with app.state.sessions() as db:
            run = fence(db)
            assert set(run.spec["frozen_catalogs"]) == {"apps/mobile/src/i18n/translations/en.json"}
        builds.append((platform, run_id))
        return {"state": "VERIFIED"}

    app.state.runs.preview_build = SimpleNamespace(tick=preview)
    release = {
        "github_release_id": 301,
        "repository": "pingdotgg/t3code",
        "tag": "v3",
        "commit_sha": head,
    }
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        SimpleNamespace(discover=lambda _: {"state": "FOUND", "release": release}),
        runs=app.state.runs,
    )
    assert scheduler.tick(now=1000) == 1
    assert app.state.runs.tick() == 2
    with app.state.sessions() as db:
        parent_id = db.scalar(select(Run.id).order_by(Run.created_at))
    parent_info = get(m2["admin"], parent_id)
    assert parent_info["state"] == "SUCCEEDED", parent_info
    with app.state.sessions() as db:
        runs = db.scalars(select(Run).order_by(Run.created_at)).all()
    assert len(runs) == 2
    assert runs[0].state == "SUCCEEDED"
    assert runs[1].state == "SUCCEEDED"
    assert runs[1].spec["scheduled_platform"] == "android"
    assert builds == [("android", runs[1].id)]
    assert scheduler.tick(now=1900) == 1
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Run)) == 2


def test_active_legacy_web_run_does_not_block_pending_android_dispatch(app, m2, tmp_path):
    pid, pool = m2["project_id"], m2["pool"]["id"]
    _, head = make_mirror(tmp_path, app.state.settings, pid)
    bind(app, pid, head)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, pid)
        project.enabled = True
        project.platforms = ["web", "android"]
    response = m2["admin"].post(
        f"{PREFIX}/projects/{pid}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={
            "schema_version": 1,
            "content": {
                "enabled": True,
                "localization_pool_id": pool,
                "build_execution": "local",
            },
        },
    )
    assert response.status_code == 201, response.text
    release = {
        "github_release_id": 401,
        "repository": "pingdotgg/t3code",
        "tag": "v4",
        "commit_sha": head,
    }
    with write_transaction(app.state.sessions) as db:
        selected = UpstreamRelease(project_id=pid, discovered_at=900, **release)
        db.add(selected)
        web_run = app.state.runs.enqueue(
            db,
            SimpleNamespace(id="scheduler"),
            pid,
            pool,
            upstream_release=selected,
            platform="web",
        )
        web_run.state = "CONFIG_BLOCKED"
        db.add(
            UpstreamPlatformRun(
                project_id=pid,
                github_release_id=401,
                platform="web",
                run_id=web_run.id,
            )
        )
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        SimpleNamespace(discover=lambda _: {"state": "FOUND", "release": release}),
        runs=app.state.runs,
    )
    assert scheduler.tick(now=1000) == 1
    with app.state.sessions() as db:
        android_link = db.get(UpstreamPlatformRun, (pid, 401, "android"))
        assert android_link is not None
        android_run = db.get(Run, android_link.run_id)
        assert android_run.spec["platforms"] == ["android"]


def test_busy_scheduler_recovers_older_release_even_after_latest_advances(app, m2, tmp_path):
    project_id, pool_id = m2["project_id"], m2["pool"]["id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head)
    with write_transaction(app.state.sessions) as db:
        db.get(Project, project_id).enabled = True
    admin = m2["admin"]
    response = admin.post(
        f"{PREFIX}/projects/{project_id}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"enabled": True, "localization_pool_id": pool_id}},
    )
    assert response.status_code == 201, response.text
    active_id = start(admin, project_id, pool_id).json()["data"]["id"]
    release = {
        "github_release_id": 201,
        "repository": "pingdotgg/t3code",
        "tag": "v2",
        "commit_sha": head,
    }
    discovery = {"state": "FOUND", "release": release}
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        SimpleNamespace(discover=lambda identity: discovery),
        runs=app.state.runs,
    )
    assert scheduler.tick(now=1000) == 1
    with app.state.sessions() as db:
        assert db.get(UpstreamRelease, (project_id, 201)).localization_run_id is None
    assert admin.post(f"{PREFIX}/runs/{active_id}/cancel").status_code == 200
    release.update(github_release_id=202, tag="v3", commit_sha="b" * 40)
    assert scheduler.tick(now=1900) == 1
    with app.state.sessions() as db:
        old_run_id = db.get(UpstreamRelease, (project_id, 201)).localization_run_id
        assert db.get(Run, old_run_id).spec["source_head"] == head
        assert db.get(UpstreamRelease, (project_id, 202)).localization_run_id is None
    assert admin.post(f"{PREFIX}/runs/{old_run_id}/cancel").status_code == 200
    discovery.clear()
    assert scheduler.tick(now=2800) == 1
    with app.state.sessions() as db:
        next_run_id = db.get(UpstreamRelease, (project_id, 202)).localization_run_id
        assert db.get(Run, next_run_id).spec["source_head"] == "b" * 40
    assert admin.post(f"{PREFIX}/runs/{next_run_id}/cancel").status_code == 200
    release["github_release_id"] = 203  # A recreated release must not trigger another run.
    discovery.update(state="FOUND", release=release)
    assert scheduler.tick(now=3700) == 1
    with app.state.sessions() as db:
        assert db.get(UpstreamRelease, (project_id, 203)).localization_run_id is None
        assert db.scalar(select(func.count()).select_from(Run)) == 3


def test_scheduler_filters_backlog_when_switching_from_pinned_nightly_to_stable(app, m2):
    project_id, pool_id = m2["project_id"], m2["pool"]["id"]
    head = "a" * 40
    bind(app, project_id, head)
    pinned = "v0.1.11-nightly.20261119.4954"
    admin = m2["admin"]
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.enabled = True
        project.platforms = ["web"]
        for identity, tag in [(200, "v0.1.10-nightly.1"), (201, "v0.1.10"), (202, pinned)]:
            db.add(
                UpstreamRelease(
                    project_id=project_id,
                    github_release_id=identity,
                    repository="pingdotgg/t3code",
                    tag=tag,
                    commit_sha=head,
                    discovered_at=identity,
                )
            )
    response = admin.post(
        f"{PREFIX}/projects/{project_id}/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"enabled": True, "localization_pool_id": pool_id}},
    )
    assert response.status_code == 201, response.text
    settings = app.state.settings.model_copy(
        update={"nightly_project_id": project_id, "nightly_tag": pinned}
    )
    discoverer = SimpleNamespace(discover=lambda identity: {"state": "NO_CHANGE"})
    scheduler = Scheduler(app.state.sessions, settings, discoverer, runs=app.state.runs)
    assert scheduler.tick(now=1000) == 1
    with app.state.sessions() as db:
        (row,) = db.scalars(select(UpstreamPlatformRun)).all()
        assert row.github_release_id == 202
        nightly_run_id = row.run_id
    assert admin.post(f"{PREFIX}/runs/{nightly_run_id}/cancel").status_code == 200

    scheduler = Scheduler(app.state.sessions, app.state.settings, discoverer, runs=app.state.runs)
    assert scheduler.tick(now=1900) == 1
    with app.state.sessions() as db:
        rows = db.scalars(select(UpstreamPlatformRun)).all()
        assert {row.github_release_id for row in rows} == {201, 202}
        stable_run_id = next(row.run_id for row in rows if row.github_release_id == 201)
    assert admin.post(f"{PREFIX}/runs/{stable_run_id}/cancel").status_code == 200
    assert scheduler.tick(now=2800) == 1
    with app.state.sessions() as db:
        assert db.get(UpstreamPlatformRun, (project_id, 200, "web")) is None


def test_missing_extractor_blocks_then_resumes(app, m2, tmp_path):
    project_id = m2["project_id"]
    mirror, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777002)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "CONFIG_BLOCKED"
    assert data["error_code"] == "CAPABILITY_MISSING"
    assert data["steps"][0]["state"] == "FAILED"

    app.state.runs.extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    with write_transaction(app.state.sessions) as db:
        db.get(Run, run_id).next_retry_at = 0
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data


def test_cancel_stops_claims(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777003)
    app.state.runs.extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    cancelled = m2["admin"].post(f"{PREFIX}/runs/{run_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["state"] == "CANCELLED"
    assert app.state.runs.tick() == 0
    assert get(m2["admin"], run_id)["steps"][0]["state"] == "CANCELLED"


def test_source_workspace_materializes_and_reuses(tmp_path):
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    found = source_workspace.find_mirror(root, project_id, head)
    assert found == mirror
    first = source_workspace.materialize(mirror, head, root / project_id / "sources")
    assert (first / "README.md").read_text(encoding="utf-8") == "locked source\n"
    second = source_workspace.materialize(mirror, head, root / project_id / "sources")
    assert second == first
    assert not list((root / project_id / "sources").glob("*.tar"))


def test_source_workspace_rejects_links(tmp_path):
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    (source / "escape").symlink_to("/etc/passwd")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    with pytest.raises(DomainError) as error:
        source_workspace.materialize(mirror, head, root / project_id / "sources")
    assert error.value.code == "SOURCE_INVALID"


def test_duplicate_active_run_is_rejected(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777004)
    first = start(m2["admin"], project_id, m2["pool"]["id"])
    assert first.status_code == 202
    second = start(m2["admin"], project_id, m2["pool"]["id"])
    assert second.status_code == 409
    assert second.json()["code"] == "OPERATION_RUNNING"


def test_cancelled_run_ignores_late_worker(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777005)
    app.state.runs.extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    claimed = app.state.runs.claim()
    assert len(claimed) == 1 and claimed[0][0] == run_id
    token = claimed[0][1]
    app.state.runs.cancel(run_id, "admin")
    app.state.runs.execute(run_id, token)
    data = get(m2["admin"], run_id)
    assert data["state"] == "CANCELLED"
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Translation)) == 0


def test_extract_uses_locked_head_not_mirror_head(app, m2, tmp_path):
    project_id = m2["project_id"]
    source = tmp_path / "upstream-locked"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked A\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "A", cwd=source)
    locked = git("rev-parse", "HEAD", cwd=source)
    mirror_a = app.state.settings.workspace_root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror_a.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror_a)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    (source / "README.md").write_text("newer B\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "B", cwd=source)
    mirror_b = app.state.settings.workspace_root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror_b)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    bind(app, project_id, locked, repo_id=777006)
    extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    app.state.runs.extractor = extractor
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data
    root, _, _ = extractor.calls[0]
    assert (root / "README.md").read_text(encoding="utf-8") == "locked A\n"
    assert data["steps"][0]["result"]["source_head"] == locked


def test_materialize_recovers_from_incomplete_target(tmp_path):
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    sources = root / project_id / "sources"
    target = sources / head[:16]
    target.mkdir(parents=True)
    (target / "junk.txt").write_text("incomplete", encoding="utf-8")
    result = source_workspace.materialize(mirror, head, sources)
    assert result == target
    assert (target / "README.md").read_text(encoding="utf-8") == "locked source\n"
    assert not (target / "junk.txt").exists()


def test_write_keeps_each_platform_separate(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777007)
    with write_transaction(app.state.sessions) as db:
        db.get(Project, project_id).platforms = ["web", "windows"]
    app.state.runs.extractor = FixtureExtractor(
        [
            ExtractedUnit(
                source="Settings",
                context="nav",
                format="plain",
                occurrences=[
                    OccurrenceInput(
                        platform="web",
                        path="src/locales/en.json",
                        runtime_key="settings",
                    ),
                    OccurrenceInput(
                        platform="windows",
                        path="src/locales/en.json",
                        runtime_key="settings",
                    ),
                ],
            )
        ]
    )
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data
    assert set(data["steps"][2]["result"]["files"]) == {"web", "windows"}
    root = app.state.settings.workspace_root / project_id / "generated"
    assert json.loads((root / "web/locales/zh-CN.json").read_text()) == {
        "settings": "中文：Settings"
    }
    assert json.loads((root / "windows/locales/zh-CN.json").read_text()) == {
        "settings": "中文：Settings"
    }


class SlowExtractor(FixtureExtractor):
    def __init__(self, units, delay):
        super().__init__(units)
        self.delay = delay

    def extract(self, source_root, source_digest_value, platforms, adapter_revision="t3code-1.0.0"):
        import time

        time.sleep(self.delay)
        return super().extract(source_root, source_digest_value, platforms, adapter_revision)


def test_long_step_renews_lease(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777008)
    app.state.settings.run_lease_seconds = 3
    app.state.runs.extractor = SlowExtractor([unit("Settings", "nav", "settings")], 4)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data


def test_cancel_during_extract_prevents_snapshot(app, m2, tmp_path):
    import threading
    import time

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777009)
    app.state.runs.extractor = SlowExtractor([unit("Settings", "nav", "settings")], 2)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    worker = threading.Thread(target=app.state.runs.tick)
    worker.start()
    time.sleep(0.5)
    app.state.runs.cancel(run_id, "admin")
    worker.join(timeout=10)
    assert not worker.is_alive()
    data = get(m2["admin"], run_id)
    assert data["state"] == "CANCELLED"
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(CatalogSnapshot)) == 0


def test_cancel_marks_only_own_translation_jobs(app, m2, tmp_path):
    from l10n_platform.storage.models import TranslationJob

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777010)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    now = int(__import__("time").time())
    with write_transaction(app.state.sessions) as db:
        owned = TranslationJob(
            project_id=project_id,
            run_id=run_id,
            unit_set_digest="sha256:" + "a" * 64,
            request_hash="sha256:" + "b" * 64,
            state="RUNNING",
            locale="zh-CN",
            created_at=now,
            updated_at=now,
        )
        standalone = TranslationJob(
            project_id=project_id,
            unit_set_digest="sha256:" + "c" * 64,
            request_hash="sha256:" + "d" * 64,
            state="RUNNING",
            locale="zh-CN",
            created_at=now,
            updated_at=now,
        )
        db.add_all([owned, standalone])
        db.flush()
        owned_id, standalone_id = owned.id, standalone.id
    app.state.runs.cancel(run_id, "admin")
    with app.state.sessions() as db:
        assert db.get(TranslationJob, owned_id).state == "CANCELLED"
        assert db.get(TranslationJob, standalone_id).state == "RUNNING"


def test_translate_guard_blocks_job_creation(app, m2):
    from l10n_platform.storage.models import TranslationJob

    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, [unit("Settings", "nav", "settings")], "extractor-guard")

    def deny(db):
        raise DomainError("RUN_CANCELLED", 409, "运行已取消")

    with pytest.raises(DomainError) as error:
        service.translate(pid, m2["pool"]["id"], guard=deny)
    assert error.value.code == "RUN_CANCELLED"
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(TranslationJob)) == 0


def test_heartbeat_does_not_revive_expired_lease(app, m2, tmp_path):
    import time

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777011)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    claimed = app.state.runs.claim(1)
    assert claimed and claimed[0][0] == run_id
    token = claimed[0][1]
    app.state.settings.run_lease_seconds = 3
    expired_at = int(time.time()) - 1
    with write_transaction(app.state.sessions) as db:
        db.get(Run, run_id).lease_expires_at = expired_at
    with app.state.runs._lease(run_id, token):
        time.sleep(1.4)
    with app.state.sessions() as db:
        assert db.get(Run, run_id).lease_expires_at == expired_at


def test_archive_generation_respects_write_limit(tmp_path):
    settings = Settings(source_max_bytes=512, source_archive_overhead_bytes=512)
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "big.bin").write_bytes(b"x" * 10000)
    git("add", ".", cwd=source)
    git("commit", "-m", "big", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    sources = root / project_id / "sources"
    with pytest.raises(DomainError) as error:
        source_workspace.materialize(mirror, head, sources, settings=settings)
    assert error.value.code == "SOURCE_LIMIT_EXCEEDED"
    assert not list(sources.glob("*.tar"))


def test_translation_job_identity_includes_run(app, m2, tmp_path):
    from l10n_platform.storage.models import TranslationJob
    from l10n_platform.translation.executor import Outcome

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777012)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    service = app.state.translation_service
    service.prepare(project_id, [unit("Settings", "nav", "settings")], "extractor-owner")
    service.executor.run = lambda ctx, units, snapshot, guard=None: Outcome()
    cli = service.translate(project_id, m2["pool"]["id"])
    run = service.translate(project_id, m2["pool"]["id"], run_id=run_id)
    assert cli["job_id"] and run["job_id"]
    assert cli["job_id"] != run["job_id"]
    with app.state.sessions() as db:
        assert db.get(TranslationJob, cli["job_id"]).run_id is None
        assert db.get(TranslationJob, run["job_id"]).run_id == run_id


def test_usage_dimensions_and_reuse_exclude_same_run_translations(app, m2, tmp_path):
    project_id, pool_id = m2["project_id"], m2["pool"]["id"]
    admin = m2["admin"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head)
    service = app.state.translation_service
    service.prepare(project_id, [unit("Save", "button", "save")], "test-extractor")
    first = start(admin, project_id, pool_id).json()["data"]["id"]
    with write_transaction(app.state.sessions) as db:
        run = db.get(Run, first)
        run.spec = {**run.spec, "scheduled_platform": "web"}
    assert service.translate(project_id, pool_id, run_id=first)["translated"] == 1
    resumed = service.translate(project_id, pool_id, run_id=first)
    assert (resumed["reused"], resumed["reuse_units"]) == (1, 0)
    for dimension, field, expected in [
        ("project", "project_id", project_id),
        ("run", "run_id", first),
        ("platform", "platform", "web"),
        ("model", "model_id", m2["model"]["id"]),
    ]:
        reply = admin.get(
            f"{PREFIX}/stats/usage/breakdown", params={"run_id": first, "group_by": dimension}
        )
        assert reply.status_code == 200, reply.text
        rows = reply.json()["data"]
        assert all(row[field] == expected for row in rows)
        assert sum(row["calls"] for row in rows) == 2
        assert sum(row["total_tokens"] for row in rows) == 15
    assert admin.post(f"{PREFIX}/runs/{first}/cancel").status_code == 200
    second = start(admin, project_id, pool_id).json()["data"]["id"]
    app.state.runs.extractor = FixtureExtractor([unit("Save", "button", "save")])
    assert app.state.runs.tick() == 1
    (reuse,) = admin.get(f"{PREFIX}/stats/reuse", params={"run_id": second}).json()["data"]
    assert reuse["reuse_units"] == 1
    assert reuse["estimated_saved_input_tokens"] == 2
    assert reuse["estimated_saved_output_tokens"] > 0


def test_heartbeat_reads_clock_after_lock_wait(app, m2, tmp_path):
    import threading
    import time

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777013)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    app.state.settings.run_lease_seconds = 3
    claimed = app.state.runs.claim(1)
    assert claimed and claimed[0][0] == run_id
    token = claimed[0][1]
    expiry = int(time.time()) + 2
    with write_transaction(app.state.sessions) as db:
        db.get(Run, run_id).lease_expires_at = expiry
    ready, release = threading.Event(), threading.Event()

    def hold():
        with write_transaction(app.state.sessions):
            ready.set()
            release.wait(6)

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(2)
    with app.state.runs._lease(run_id, token):
        time.sleep(3.2)
        release.set()
    holder.join(timeout=3)
    with app.state.sessions() as db:
        assert db.get(Run, run_id).lease_expires_at == expiry


def _prepare_mobile_mirror(app, m2, tmp_path, *, repo_id, release_id, page_visibility):
    project_id, pool_id = m2["project_id"], m2["pool"]["id"]
    mirror, _ = make_mirror(tmp_path, app.state.settings, project_id)
    catalog = "apps/mobile/src/i18n/translations/en.json"
    work = tmp_path / f"mobile-work-{release_id}"
    git("clone", str(mirror), str(work), cwd=tmp_path)
    (work / catalog).parent.mkdir(parents=True, exist_ok=True)
    (work / catalog).write_text('{"aaaaaaaa":"Settings"}', encoding="utf-8")
    git("add", ".", cwd=work)
    git("commit", "-m", "add mobile catalog", cwd=work)
    head = git("rev-parse", "HEAD", cwd=work)
    release_mirror = tmp_path / f"mobile-release-{release_id}.git"
    git("clone", "--bare", str(work), str(release_mirror), cwd=tmp_path)
    bind(app, project_id, head, repo_id=repo_id)
    with write_transaction(app.state.sessions) as db:
        project = db.get(Project, project_id)
        project.platforms = ["android"]
        project.page_visibility = page_visibility
        project.enabled = True
        slug = project.slug
        upstream = UpstreamRelease(
            project_id=project_id,
            github_release_id=release_id,
            repository="pingdotgg/t3code",
            tag=f"v9.0.{release_id}",
            commit_sha=head,
            discovered_at=int(time.time()),
        )
        db.add(upstream)
        db.flush()
        run = app.state.runs.enqueue(
            db,
            SimpleNamespace(id="scheduler"),
            project_id,
            pool_id,
            upstream_release=upstream,
            platform="android",
        )
        run_id = run.id
    app.state.runs.extractor = FixtureExtractor(
        [
            ExtractedUnit(
                source="Settings",
                context="nav",
                format="plain",
                occurrences=[
                    OccurrenceInput(platform="android", path=catalog, runtime_key="aaaaaaaa")
                ],
            )
        ]
    )
    app.state.runs.release_source = SimpleNamespace(
        open=lambda *args: contextmanager(lambda: (yield release_mirror))()
    )
    return project_id, slug, head, run_id


def test_single_platform_cloud_android_persists_candidate_destination(app, m2, tmp_path):
    _, _, head, run_id = _prepare_mobile_mirror(
        app, m2, tmp_path, repo_id=777014, release_id=901, page_visibility="private"
    )
    destination = ["binding", "fixture", "mirror", 999, "url", "connection", 41]

    def push_candidate(*args):
        return {
            "candidate_sha": head,
            "candidate_ref": f"refs/heads/l10nflow/candidate/{run_id}",
            "github_repo_id": 999,
            "_delivery_destination": destination,
        }

    app.state.runs.candidate_delivery = SimpleNamespace(
        push=push_candidate,
        authorize_receipt=lambda db, project, dest: None,
    )
    observed = {}

    def hosted_tick(identity, *, fence, commit, frozen_digest):
        with app.state.sessions() as db:
            observed["dest"] = fence(db).spec.get("candidate_destination")
        return {"state": "VERIFIED", "artifact_id": None}

    app.state.runs.hosted_builds["android"] = SimpleNamespace(tick=hosted_tick)
    assert app.state.runs.tick() == 1
    assert observed["dest"] == destination
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data


def test_publish_android_accepts_unattached_preview_artifact(app, m2, tmp_path):
    from l10n_platform.release.service import initialize_signing_key

    app.state.settings.public_base_url = "https://downloads.example.test"
    initialize_signing_key(app.state.settings.signing_key_file)
    project_id, slug, head, run_id = _prepare_mobile_mirror(
        app, m2, tmp_path, repo_id=777015, release_id=902, page_visibility="public"
    )
    app.state.settings.release_retention_count = 1
    with write_transaction(app.state.sessions) as db:
        from l10n_platform.release import versioning
        from l10n_platform.storage.models import Release

        old = versioning.reserve(db, project_id, "android")
        old.state, old.published_at = "PUBLISHED", 1
        old_id = old.id
    with write_transaction(app.state.sessions) as db:
        artifact = app.state.artifact_store.put(
            db,
            project_id,
            b"PK\x03\x04unsigned-apk",
            "installer",
            visibility="private",
            stage="unsigned",
            candidate_sha=head,
        )
        artifact_id = artifact.id
    app.state.runs.hosted_builds.pop("android", None)
    app.state.runs.candidate_delivery = SimpleNamespace(
        push=lambda *args: {
            "candidate_sha": head,
            "candidate_ref": f"refs/heads/l10nflow/candidate/{run_id}",
            "github_repo_id": 999,
            "_delivery_destination": ["binding", "fixture", "mirror", 999, "url", "connection", 41],
        },
        authorize_receipt=lambda *args, **kwargs: None,
    )
    app.state.runs.preview_build = SimpleNamespace(
        tick=lambda platform, identity, *, fence, frozen_digest: {
            "state": "VERIFIED",
            "artifact_id": artifact_id,
            "provider": "kaggle",
        }
    )
    app.state.runs.platform_releases = app.state.platform_releases
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data
    published = next(step["result"] for step in data["steps"] if step["name"] == "PUBLISH")
    assert published["state"] == "PUBLISHED"
    assert published["artifact_id"] == artifact_id
    channel = m2["admin"].get(
        f"/api/public/v1/projects/{slug}/channels/android/arm64-v8a/stable.json"
    )
    assert channel.status_code == 200, channel.text
    assert channel.json()["signed"]["release"]["version"] == published["version"]
    with app.state.sessions() as db:
        assert db.get(Release, old_id).state == "ARCHIVED"


def test_retry_failed_hosted_run_rebinds_upstream_and_reuses_reserved_release(app, m2):
    admin = m2["admin"]
    project_id = m2["project_id"]
    with app.state.sessions.begin() as db:
        db.add(
            UpstreamRelease(
                project_id=project_id,
                github_release_id=9001,
                repository="owner/repo",
                tag="v0.1.13",
                commit_sha="a" * 40,
                discovered_at=1000,
            )
        )
        failed = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="FAILED",
            phase="WINDOWS_BUILD",
            error_code="BUILD_INVALID",
            spec={
                "shared_run_id": new_id(),
                "upstream_release_id": 9001,
                "source_head": "a" * 40,
                "source_digest": "sha256:" + "1" * 64,
                "build_execution": "cloud",
                "locale": "zh-CN",
                "platforms": ["windows"],
                "scheduled_platform": "windows",
                "steps": ["WINDOWS_BUILD", "PUBLISH"],
                "shared_candidate": {"candidate_sha": "b" * 40},
                "frozen_catalogs": {"zh-CN": {"a": "b"}},
            },
            created_at=1000,
            updated_at=1001,
        )
        db.add(failed)
        db.flush()
        failed_id = failed.id
        db.add(
            UpstreamPlatformRun(
                project_id=project_id,
                github_release_id=9001,
                platform="windows",
                run_id=failed_id,
            )
        )

    resp = admin.post(f"/api/admin/v1/runs/{failed_id}/retry")
    assert resp.status_code == 202, resp.text
    retried_id = resp.json()["data"]["id"]
    assert retried_id != failed_id
    assert resp.json()["data"]["state"] == "PENDING"
    assert admin.post(f"/api/admin/v1/runs/{failed_id}/retry").status_code == 409
    claimed = app.state.runs.claim(10)
    assert [item[0] for item in claimed] == [retried_id]
    with app.state.sessions.begin() as db:
        link = db.get(UpstreamPlatformRun, (project_id, 9001, "windows"))
        assert link is not None and link.run_id == retried_id
        retried_row = db.get(Run, retried_id)
        assert retried_row.spec.get("frozen_catalogs") == {"zh-CN": {"a": "b"}}
        retried_row.state = "FAILED"
    resp2 = admin.post(f"/api/admin/v1/runs/{retried_id}/retry")
    assert resp2.status_code == 202, resp2.text
    retried2_id = resp2.json()["data"]["id"]
    # Replaying the older failed run_id must not hijack the newer UpstreamPlatformRun link.
    assert admin.post(f"/api/admin/v1/runs/{failed_id}/retry").status_code == 409
    with app.state.sessions() as db:
        link = db.get(UpstreamPlatformRun, (project_id, 9001, "windows"))
        assert link is not None and link.run_id == retried2_id


def test_preupgrade_reserved_android_checkpoint_updates_source_sha_to_upstream(app, m2):
    from l10n_platform.release.service import initialize_signing_key
    from l10n_platform.storage.models import Release, RunStep

    app.state.settings.public_base_url = "https://downloads.example.test"
    initialize_signing_key(app.state.settings.signing_key_file)
    project_id = m2["project_id"]
    with app.state.sessions.begin() as db:
        db.get(Project, project_id).page_visibility = "public"
        release = Release(
            project_id=project_id,
            platform="android",
            version="1.0.1",
            source_sha="b" * 40,
            state="RESERVED",
            created_at=100,
        )
        db.add(release)
        db.flush()
        artifact = app.state.artifact_store.put(
            db, project_id, b"apk-bytes", "installer", candidate_sha="b" * 40, release_id=release.id
        )
        run = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="RUNNING",
            phase="PUBLISH",
            lease_token="tok-1",
            lease_expires_at=9999999999,
            spec={
                "source_head": "a" * 40,
                "shared_candidate": {"candidate_sha": "b" * 40, "source_head": "a" * 40},
                "android_publish": {"version": "1.0.1", "artifact_id": artifact.id},
            },
            created_at=100,
            updated_at=100,
        )
        db.add(run)
        db.flush()
        db.add(
            RunStep(
                run_id=run.id,
                project_id=project_id,
                name="ANDROID_BUILD",
                position=1,
                state="SUCCEEDED",
                result={"artifact_id": artifact.id},
                created_at=100,
                updated_at=100,
            )
        )
        run_id = run.id

    app.state.runs.platform_releases = app.state.platform_releases
    result = app.state.runs._publish_android(run_id, "tok-1")
    assert result["state"] == "PUBLISHED"
    assert result["manifest"]["signed"]["release"]["upstream_commit"] == "a" * 40
    with app.state.sessions() as db:
        assert (
            db.scalar(select(Release).where(Release.project_id == project_id)).source_sha
            == "a" * 40
        )


def test_preupgrade_reserved_android_direct_admin_publish_updates_source_sha_to_upstream(app, m2):
    from l10n_platform.release.service import initialize_signing_key
    from l10n_platform.storage.models import Release

    app.state.settings.public_base_url = "https://downloads.example.test"
    initialize_signing_key(app.state.settings.signing_key_file)
    admin = m2["admin"]
    project_id = m2["project_id"]
    with app.state.sessions.begin() as db:
        proj = db.get(Project, project_id)
        proj.enabled = True
        proj.page_visibility = "public"
        proj_slug = proj.slug
        release = Release(
            project_id=project_id,
            platform="android",
            version="1.0.1",
            source_sha="b" * 40,
            state="RESERVED",
            created_at=100,
        )
        db.add(release)
        db.flush()
        artifact = app.state.artifact_store.put(
            db,
            project_id,
            b"apk-bytes",
            "installer",
            stage="final",
            candidate_sha="b" * 40,
            release_id=release.id,
        )
        release.release_lock = {
            "delivery_intent": "android_website",
            "hosted_download": {
                "artifact_id": artifact.id,
                "kind": "installer",
                "sha256": artifact.sha256,
                "candidate_sha": "b" * 40,
            },
        }
        db.add(
            Run(
                project_id=project_id,
                kind="LOCALIZE",
                state="RUNNING",
                phase="PUBLISH",
                spec={
                    "source_head": "a" * 40,
                    "shared_candidate": {"candidate_sha": "b" * 40, "source_head": "a" * 40},
                    "android_publish": {"version": "1.0.1", "artifact_id": artifact.id},
                },
                created_at=100,
                updated_at=100,
            )
        )
        artifact_id = artifact.id

    resp = admin.post(
        f"/api/admin/v1/projects/{project_id}/releases/1.0.1/publish",
        json={"platform": "android", "artifact_ids": [artifact_id], "source_sha": "b" * 40},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["source_sha"] == "a" * 40
    replay_old = admin.post(
        f"/api/admin/v1/projects/{project_id}/releases/1.0.1/publish",
        json={"platform": "android", "artifact_ids": [artifact_id], "source_sha": "b" * 40},
    )
    assert replay_old.status_code == 200, replay_old.text
    assert replay_old.json()["data"]["source_sha"] == "a" * 40
    replay_wrong = admin.post(
        f"/api/admin/v1/projects/{project_id}/releases/1.0.1/publish",
        json={"platform": "android", "artifact_ids": [artifact_id], "source_sha": "c" * 40},
    )
    assert replay_wrong.status_code == 409, replay_wrong.text
    from l10n_platform.policies import resolve_channel_arch

    arch = resolve_channel_arch(app.state.settings, "android")
    channel = admin.get(f"/api/public/v1/projects/{proj_slug}/channels/android/{arch}/stable.json")
    assert channel.status_code == 200, channel.text
    assert channel.json()["signed"]["release"]["upstream_commit"] == "a" * 40
    assert channel.json()["signed"]["sequence"] == 1


def test_build_with_explicit_release_id_disambiguates_legacy_and_validates_platform(app, m2):
    from l10n_platform.storage.models import Release

    admin = m2["admin"]
    project_id = m2["project_id"]
    with app.state.sessions.begin() as db:
        legacy = Release(
            project_id=project_id,
            platform="legacy",
            version="1.0.1",
            source_sha="a" * 40,
            state="RESERVED",
            created_at=100,
        )
        web_rel = Release(
            project_id=project_id,
            platform="web",
            version="1.0.1",
            source_sha="a" * 40,
            state="RESERVED",
            created_at=101,
        )
        linux_rel = Release(
            project_id=project_id,
            platform="linux",
            version="1.0.1",
            source_sha="a" * 40,
            state="RESERVED",
            created_at=102,
        )
        db.add_all([legacy, web_rel, linux_rel])
        db.flush()
        legacy_id, linux_id = legacy.id, linux_rel.id

    ok = admin.post(
        f"/api/admin/v1/projects/{project_id}/builds",
        json={
            "release_id": legacy_id,
            "release_version": "1.0.1",
            "platform": "web",
            "arch": "x64",
            "candidate_sha": "a" * 40,
            "toolchain_digest": "sha256:" + "0" * 64,
            "kind": "web_bundle",
        },
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["data"]["release_id"] == legacy_id

    mismatch = admin.post(
        f"/api/admin/v1/projects/{project_id}/builds",
        json={
            "release_id": linux_id,
            "release_version": "1.0.1",
            "platform": "web",
            "arch": "x64",
            "candidate_sha": "a" * 40,
            "toolchain_digest": "sha256:" + "0" * 64,
            "kind": "web_bundle",
        },
    )
    assert mismatch.status_code == 409, mismatch.text


def test_retry_failed_shared_windows_upgrades_v2_translation_patch_to_v3(app, m2, tmp_path):
    import base64
    import gzip
    import hashlib
    import json
    from types import SimpleNamespace

    from l10n_platform.application.candidate_commit import WINDOWS_PACKAGER
    from l10n_platform.application.scheduled_windows import ScheduledWindows
    from l10n_platform.storage.models import Release

    admin = m2["admin"]
    project_id = m2["project_id"]
    parent_id = new_id()
    v2_files = {
        WINDOWS_PACKAGER: "export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = 104;\n",
        "apps/desktop/src/locales/zh-CN.json": '{"hello":"你好"}',
    }
    v2_patch = gzip.compress(
        json.dumps(v2_files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(),
        mtime=0,
    )
    v2_encoded = base64.b64encode(v2_patch).decode("ascii")
    v2_sha256 = hashlib.sha256(v2_patch).hexdigest()

    with app.state.sessions.begin() as db:
        proj = db.get(Project, project_id)
        proj.enabled = True
        proj.build_repository = {
            "owner": "fixture",
            "name": "win-build",
            "repository_id": 2,
            "installation_id": 1,
            "public": False,
            "branch": None,
            "multi_platform": True,
            "installation_verified": True,
        }
        db.add(
            UpstreamRelease(
                project_id=project_id,
                github_release_id=9002,
                repository="owner/repo",
                tag="v0.1.13",
                commit_sha="a" * 40,
                discovered_at=1000,
            )
        )
        db.add(
            Release(
                project_id=project_id,
                platform="windows",
                version="1.0.1",
                source_sha=None,
                state="RESERVED",
                release_lock={"delivery_intent": "windows_website"},
                created_at=1000,
            )
        )
        db.add(
            Run(
                id=parent_id,
                project_id=project_id,
                kind="LOCALIZE",
                state="SUCCEEDED",
                phase="SUCCEEDED",
                spec={
                    "source_head": "a" * 40,
                    "windows_packager_policy": "reviewed-packager-v2",
                    "translation_patch": v2_encoded,
                },
                created_at=1000,
                updated_at=1000,
            )
        )
        failed = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="FAILED",
            phase="WINDOWS_BUILD",
            error_code="BUILD_INVALID",
            spec={
                "shared_run_id": parent_id,
                "upstream_release_id": 9002,
                "source_head": "a" * 40,
                "source_digest": "sha256:" + "1" * 64,
                "build_execution": "cloud",
                "locale": "zh-CN",
                "platforms": ["windows"],
                "scheduled_platform": "windows",
                "steps": ["WINDOWS_BUILD", "PUBLISH"],
                "windows_build": {"version": "1.0.1"},
                "candidate_destination": [
                    f"cloud:{project_id}",
                    "fixture",
                    "win-build",
                    2,
                    "url",
                    None,
                    1,
                ],
                "shared_candidate": {
                    "candidate_sha": "b" * 40,
                    "source_head": "a" * 40,
                    "github_repo_id": 2,
                    "patch_lock": {
                        "source_repository": "owner/repo",
                        "source_sha": "a" * 40,
                        "project_slug": proj.slug,
                        "timestamp": 1000,
                        "patch_sha256": v2_sha256,
                    },
                },
            },
            created_at=1000,
            updated_at=1001,
        )
        db.add(failed)
        db.flush()
        failed_id = failed.id
        db.add(
            UpstreamPlatformRun(
                project_id=project_id,
                github_release_id=9002,
                platform="windows",
                run_id=failed_id,
            )
        )

    resp = admin.post(f"/api/admin/v1/runs/{failed_id}/retry")
    assert resp.status_code == 202, resp.text
    retried_id = resp.json()["data"]["id"]

    pushed = []

    class _FakeTransport:
        def __init__(self, *args, **kwargs):
            pass

        def push_patch(self, url, token, run_id, patch, timestamp):
            pushed.append(patch)
            return "c" * 40, f"refs/heads/l10nflow/patch/{run_id}"

    class _FakeWindowsBuild:
        def __init__(self, client, settings, selected, collection, **kwargs):
            from l10n_platform.application.windows_build import WindowsBuild

            self._inner = WindowsBuild(
                client,
                settings,
                selected,
                collection,
                source_factory=_FakeTransport,
                **kwargs,
            )
            self._inner._authorize = lambda *a, **kw: ("owner/win-build", "tok", {"workflow_id": 1})
            self._inner.dispatch = lambda *a, **kw: {"dispatch_id": "d-1"}

        def __getattr__(self, name):
            return getattr(self._inner, name)

    import l10n_platform.application.scheduled_windows as sw_mod

    orig_wb = sw_mod.WindowsBuild
    sw_mod.WindowsBuild = _FakeWindowsBuild
    try:
        svc = ScheduledWindows(
            app.state.sessions,
            app.state.settings,
            SimpleNamespace(
                network_snapshot=lambda db, pid: None,
                client=lambda snap: SimpleNamespace(network=None),
            ),
            SimpleNamespace(authorize_receipt=lambda *a, **kw: None),
            None,
            app.state.build_service,
            app.state.artifact_store,
        )
        with app.state.sessions.begin() as db:
            run_row = db.get(Run, retried_id)
            run_row.state = "RUNNING"
            run_row.lease_token = "tok-win"
            run_row.lease_expires_at = 9999999999
            shared_candidate = dict(run_row.spec["shared_candidate"])

        def _fence(db):
            return db.get(Run, retried_id, populate_existing=True)

        svc.tick(
            retried_id,
            fence=_fence,
            frozen_digest="sha256:" + "1" * 64,
            commit=shared_candidate,
        )
    finally:
        sw_mod.WindowsBuild = orig_wb

    assert len(pushed) == 1
    upgraded_files = json.loads(gzip.decompress(pushed[0]))
    assert "WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = 128;" in upgraded_files[WINDOWS_PACKAGER]
    with app.state.sessions.begin() as db:
        retried_row = db.get(Run, retried_id)
        assert (
            retried_row.spec["shared_candidate"]["patch_lock"]["patch_sha256"]
            == hashlib.sha256(pushed[0]).hexdigest()
        )
        releases = list(
            db.scalars(
                select(Release).where(
                    Release.project_id == project_id, Release.platform == "windows"
                )
            )
        )
        assert len(releases) == 1 and releases[0].version == "1.0.1"
        retried_row.state = "FAILED"

    # Retrying an already-upgraded retry a second time must preserve its upgraded translation_patch.
    resp2 = admin.post(f"/api/admin/v1/runs/{retried_id}/retry")
    assert resp2.status_code == 202, resp2.text
    retried2_id = resp2.json()["data"]["id"]
    with app.state.sessions.begin() as db:
        row2 = db.get(Run, retried2_id)
        row2.state = "RUNNING"
        row2.lease_token = "tok-win-2"
        row2.lease_expires_at = 9999999999
        commit2 = dict(row2.spec["shared_candidate"])
    sw_mod.WindowsBuild = _FakeWindowsBuild
    try:
        svc.tick(
            retried2_id,
            fence=lambda db: db.get(Run, retried2_id, populate_existing=True),
            frozen_digest="sha256:" + "1" * 64,
            commit=commit2,
        )
    finally:
        sw_mod.WindowsBuild = orig_wb
    assert len(pushed) == 2


@pytest.mark.parametrize("platform", ["web", "linux"])
def test_manual_website_publish_records_receipt_only_on_matching_verified_run(app, m2, platform):
    from l10n_platform.release.service import initialize_signing_key
    from l10n_platform.storage.models import BuildJob, Release

    app.state.settings.public_base_url = "https://downloads.example.test"
    initialize_signing_key(app.state.settings.signing_key_file)
    admin = m2["admin"]
    project_id = m2["project_id"]
    with app.state.sessions.begin() as db:
        proj = db.get(Project, project_id)
        proj.enabled = True
        proj.page_visibility = "public"
        release = Release(
            project_id=project_id,
            platform=platform,
            version="1.0.1",
            source_sha="a" * 40,
            state="RESERVED",
            release_lock={"delivery_intent": f"{platform}_website"},
            created_at=100,
        )
        db.add(release)
        db.flush()
        kind = "web_bundle" if platform == "web" else "installer"
        artifact = app.state.artifact_store.put(
            db,
            project_id,
            b"bundle-bytes",
            kind,
            stage="final",
            candidate_sha="b" * 40,
            release_id=release.id,
        )
        release.release_lock = {
            "delivery_intent": f"{platform}_website",
            "hosted_download": {
                "artifact_id": artifact.id,
                "kind": kind,
                "sha256": artifact.sha256,
                "candidate_sha": "b" * 40,
            },
        }
        failed_job = BuildJob(
            project_id=project_id,
            release_id=release.id,
            platform=platform,
            arch="x64",
            candidate_sha="b" * 40,
            toolchain_digest="sha256:" + "0" * 64,
            kind=kind,
            state="FAILED",
            attempts=1,
            created_at=100,
            updated_at=100,
        )
        ok_job = BuildJob(
            project_id=project_id,
            release_id=release.id,
            platform=platform,
            arch="x64",
            candidate_sha="b" * 40,
            toolchain_digest="sha256:" + "0" * 64,
            kind=kind,
            state="VERIFIED",
            attempts=1,
            result_json={"artifacts": [{"artifact_id": artifact.id}]},
            created_at=101,
            updated_at=101,
        )
        db.add_all([failed_job, ok_job])
        db.flush()
        failed_run = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="FAILED",
            phase=f"{platform.upper()}_BUILD",
            spec={
                "source_head": "a" * 40,
                f"{platform}_build": {"version": "1.0.1", "job_id": failed_job.id},
            },
            created_at=100,
            updated_at=100,
        )
        ok_run = Run(
            project_id=project_id,
            kind="LOCALIZE",
            state="RUNNING",
            phase="PUBLISH",
            spec={
                "source_head": "a" * 40,
                f"{platform}_build": {"version": "1.0.1", "job_id": ok_job.id},
            },
            created_at=101,
            updated_at=101,
        )
        db.add_all([failed_run, ok_run])
        db.flush()
        failed_run_id, ok_run_id, artifact_id = failed_run.id, ok_run.id, artifact.id

    resp = admin.post(
        f"/api/admin/v1/projects/{project_id}/releases/1.0.1/publish",
        json={"platform": platform, "artifact_ids": [artifact_id]},
    )
    assert resp.status_code == 200, resp.text
    with app.state.sessions() as db:
        assert f"{platform}_publish" not in db.get(Run, failed_run_id).spec
        pub = db.get(Run, ok_run_id).spec.get(f"{platform}_publish")
        assert pub is not None and pub["artifact_id"] == artifact_id and pub["state"] == "PUBLISHED"
