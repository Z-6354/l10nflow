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


def make_mirror(tmp_path, settings, project_id):
    source = tmp_path / f"upstream-{new_id()}"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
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
    mirror, head = make_mirror(tmp_path, app.state.settings, project_id)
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
    assert data["steps"][1]["result"]["translated"] == 2
    assert data["steps"][2]["result"]["files"]["web"]["entries"] == 2
    root, platforms, _ = extractor.calls[0]
    assert (root / "README.md").read_text(encoding="utf-8") == "locked source\n"
    assert platforms == ["web"]
    generated = app.state.settings.workspace_root / project_id / "generated" / "web"
    assert (generated / "locales" / "zh-CN.json").is_file()
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Translation)) == 2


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
        client=lambda snapshot: SimpleNamespace(network=egress),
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
    scheduler = Scheduler(
        app.state.sessions,
        app.state.settings,
        GithubReleaseDiscoverer(app.state.sessions, github)
        if full_website
        else SimpleNamespace(discover=lambda identity: {"state": "FOUND", "release": release}),
        runs=app.state.runs,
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

            def collect(self, submitted, *, job_id, source_ids, guard, authorize):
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
                    setattr(
                        project,
                        f"{full_website}_repository",
                        {
                            "owner": target.owner,
                            "name": target.name,
                            "repository_id": target.repository_id,
                            "installation_id": target.installation_id,
                            "installation_verified": True,
                        },
                    )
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
        (file,) = record["files"]
        assert file["sha256"] == hashlib.sha256(payload).hexdigest()
        assert client.get(file["url"]).content == payload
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
        assert (extractor.calls[0][0] / "README.md").read_text() == "new release source"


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
        for platform, expected in {
            "windows": ["WINDOWS_LOCAL_BUILD"] if execution else ["WINDOWS_BUILD", "PUBLISH"],
            "android": ["ANDROID_BUILD"],
        }.items():
            link = db.get(UpstreamPlatformRun, (pid, 201, platform))
            spec = db.get(Run, link.run_id).spec
            assert spec["build_execution"] == (execution or "cloud")
            assert spec["platforms"] == [platform]
            assert spec["steps"][4:] == expected


def test_missing_windows_catalog_does_not_block_android(app, m2, tmp_path):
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
        json={"schema_version": 1, "content": {"enabled": True, "localization_pool_id": pool}},
    )
    assert response.status_code == 201, response.text

    @contextmanager
    def open_source(project_id, release_id, sha, guard):
        assert (project_id, release_id, sha) == (pid, 201, head)
        guard()
        yield release_mirror

    app.state.runs.release_source = SimpleNamespace(open=open_source)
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


def test_archive_generation_respects_write_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(source_workspace, "MAX_ARCHIVE", 1024)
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
        source_workspace.materialize(mirror, head, sources)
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
