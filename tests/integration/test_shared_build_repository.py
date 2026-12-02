import base64
import gzip
import json
import time
from contextlib import nullcontext
from dataclasses import asdict
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text

from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.application.build_service import BuildService
from l10n_platform.application.candidate_delivery import GithubCandidateDelivery
from l10n_platform.application.onboarding import queue_onboarding
from l10n_platform.application.scheduled_windows import ScheduledWindows
from l10n_platform.application.upstream_release_source import UpstreamReleaseSource
from l10n_platform.application.windows_build import WindowsBuild, WindowsBuildRepository
from l10n_platform.application.windows_repository import WindowsRepositoryProvisioner
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.projects import OnboardInput, RepositoryInspection
from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.release import versioning
from l10n_platform.storage.db import make_engine, migrate
from l10n_platform.storage.models import (
    Admin,
    Operation,
    OutboxRecord,
    Project,
    ProjectSchedule,
    RepositoryBinding,
    RepositoryJob,
    ResourcePool,
    Run,
    RunStep,
)


def test_upgrade_preserves_legacy_bindings_and_referenced_projects(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'upgrade.sqlite'}")
    config = Config()
    migrations = Path(__file__).resolve().parents[2] / "src/l10n_platform/storage/migrations"
    config.set_main_option("script_location", str(migrations))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0025_android_repository")
    established = {"name": "windows-build", "repository_id": 101, "installation_verified": True}
    intent = {"name": "android-build", "operation_id": "creation-intent"}
    with engine.begin() as db:
        db.execute(
            text(
                "INSERT INTO projects (id, slug, name, adapter_id, upstream_url, owner, "
                "repo_name, platforms, enabled, source_visibility, artifact_visibility, "
                "page_visibility, row_version, created_at, windows_repository, android_repository) "
                "VALUES ('project-1', 'example', 'Example', 'generic', "
                "'https://github.com/example/project', 'owner', 'mirror', '[\"windows\"]', "
                "1, 'private', 'private', 'public', 1, 0, :windows, :android)"
            ),
            {"windows": json.dumps(established), "android": json.dumps(intent)},
        )
        db.execute(
            text(
                "INSERT INTO operations (id, project_id, state, phase, code, created_at) "
                "VALUES ('operation-1', 'project-1', 'SUCCEEDED', 'HISTORY_VERIFIED', '', 0)"
            )
        )

    migrate(engine)

    with engine.connect() as db:
        row = db.execute(
            text("SELECT build_repository, legacy_build_repositories FROM projects")
        ).one()
        assert row.build_repository is None
        assert json.loads(row.legacy_build_repositories) == {
            "windows": established,
            "android": intent,
        }
        assert db.execute(text("SELECT project_id FROM operations")).scalar_one() == "project-1"
        assert list(db.execute(text("PRAGMA foreign_key_check"))) == []
    names = {column["name"] for column in inspect(engine).get_columns("projects")}
    assert not names & {
        "windows_repository",
        "android_repository",
        "linux_repository",
        "web_repository",
    }


def test_public_onboarding_shares_verified_repository_without_importing_history(
    app, m1, m2, monkeypatch
):
    state = app.state
    state.settings.shared_build_repository = "shared-owner/builds"
    state.settings.shared_build_repository_id = 203
    state.settings.shared_build_installation_id = 42
    controller = state.project_service
    controller.source_factory = Mock(side_effect=AssertionError("must not prepare Git source"))
    client = Mock()
    client.json.side_effect = lambda method, path, token, **kw: {
        "private": False,
        "full_name": path.removeprefix("/repos/"),
    }
    monkeypatch.setattr(state.github, "client", lambda snapshot: client)
    preflight = Mock(side_effect=AssertionError("must not preflight private repository creation"))
    monkeypatch.setattr(state.github, "preflight", preflight)
    validate = Mock()
    monkeypatch.setattr(
        "l10n_platform.application.project_service.verify_shared_workflows", validate
    )

    projects = []
    with state.sessions.begin() as db:
        db.get(ResourcePool, m2["pool"]["id"]).project_id = None
        actor = db.scalar(select(Admin))
        for name in ("one", "two"):
            repository = f"example/{name}"
            projects.append(
                queue_onboarding(
                    db,
                    actor,
                    RepositoryInspection(
                        repository=repository,
                        default_branch="main",
                        latest_tag="v1",
                        github_release_id=1,
                        source_sha="a" * 40,
                        adapter_id="generic",
                        catalogs=["locales/en.json"],
                        platforms=["web", "linux"],
                    ),
                    OnboardInput(repository=repository, public=True),
                    controller,
                )
            )
    state.settings.shared_build_repository = None
    first_operation = projects[0]["operation_id"]
    assert controller.step(first_operation)
    with state.sessions() as db:
        assert db.get(Operation, first_operation).state == "CONFIG_BLOCKED"
        assert db.get(Project, projects[0]["project_id"]).build_repository is None
    preflight.assert_not_called()
    controller.source_factory.assert_not_called()

    state.settings.shared_build_repository = "shared-owner/builds"
    with state.sessions.begin() as db:
        controller.enqueue(
            db, db.scalar(select(Admin)), projects[0]["project_id"], m1["connection_id"]
        )
    for item in projects:
        assert controller.step(item["operation_id"])
    assert validate.call_count == 2
    controller.source_factory.assert_not_called()
    preflight.assert_not_called()
    branches = set()
    with state.sessions() as db:
        for item, call in zip(projects, validate.call_args_list, strict=True):
            pid = item["project_id"]
            project = db.get(Project, pid)
            assert project.enabled
            assert db.get(Operation, item["operation_id"]).phase == "BUILD_BRANCH_BOUND"
            target = call.args[2]
            assert project.build_repository == {**asdict(target), "installation_verified": True}
            assert target.branch == f"projects/{project.slug}"
            assert target.repository_id == 203
            branches.add(target.branch)
            assert db.scalar(select(OutboxRecord).where(OutboxRecord.project_id == pid)) is None
            assert (
                db.scalar(select(RepositoryBinding).where(RepositoryBinding.project_id == pid))
                is None
            )
    assert len(branches) == 2

    provisioner = WindowsRepositoryProvisioner(
        state.sessions, state.github, Mock(), platform="android"
    )
    target = validate.call_args.args[2]
    pid = projects[-1]["project_id"]
    destination = (
        f"cloud:{pid}",
        target.owner,
        target.name,
        203,
        "https://github.com/shared-owner/builds.git",
        None,
        42,
    )
    assert provisioner.resolve(pid, destination, fence=lambda db: None) == target
    with state.sessions.begin() as db:
        db.get(Project, pid).page_visibility = "private"
    with pytest.raises(DomainError, match="DESTINATION_DENIED"):
        provisioner.resolve(pid, destination, fence=lambda db: None)


def test_established_public_project_rebinds_to_shared_repository(app, m1, monkeypatch):
    state = app.state
    controller = state.project_service
    pid = m1["project"]["project_id"]

    def enqueue():
        with state.sessions.begin() as db:
            operation = controller.enqueue(db, db.scalar(select(Admin)), pid, m1["connection_id"])
            return operation.id, operation.state, operation.phase

    identity, _, _ = enqueue()
    assert controller.step(identity)
    with state.sessions.begin() as db:
        assert db.get(RepositoryJob, identity).source_snapshot
        assert db.scalar(select(OutboxRecord)).state == "CONFIRMED"
        project = db.get(Project, pid)
        project.page_visibility = "public"
        legacy = {"linux": {"repository_id": 501, "installation_verified": True}}
        project.legacy_build_repositories = legacy
    assert enqueue() == (identity, "SUCCEEDED", "HISTORY_VERIFIED")

    state.settings.shared_build_repository = "shared-owner/builds"
    state.settings.shared_build_repository_id = 203
    state.settings.shared_build_installation_id = 42
    client = Mock()
    client.json.side_effect = lambda method, path, token, **kw: {
        "private": False,
        "full_name": path.removeprefix("/repos/"),
    }
    monkeypatch.setattr(state.github, "client", lambda snapshot: client)
    controller.source_factory = Mock(side_effect=AssertionError("must not reimport Git history"))
    verify = Mock(
        side_effect=[DomainError("NETWORK_UNAVAILABLE", 503, "retry", retryable=True), None]
    )
    monkeypatch.setattr("l10n_platform.application.project_service.verify_shared_workflows", verify)

    queued, state_name, _ = enqueue()
    assert (queued, state_name) == (identity, "PENDING")
    assert controller.step(identity)
    with state.sessions() as db:
        assert db.get(Operation, identity).state == "WAITING_NETWORK"
        assert db.get(Project, pid).build_repository is None
    assert enqueue()[1] == "PENDING"
    assert controller.step(identity)
    assert enqueue() == (identity, "SUCCEEDED", "BUILD_BRANCH_BOUND")
    assert not controller.step(identity)
    with state.sessions() as db:
        project = db.get(Project, pid)
        target = verify.call_args.args[2]
        assert target.branch == f"projects/{project.slug}"
        assert project.build_repository == {**asdict(target), "installation_verified": True}
        assert project.legacy_build_repositories == legacy
        assert db.get(RepositoryJob, identity).source_snapshot
        assert db.scalar(select(RepositoryBinding)).github_repo_id == 999
        assert db.scalar(select(OutboxRecord)).state == "CONFIRMED"
    controller.source_factory.assert_not_called()
    assert verify.call_count == 2


@pytest.mark.parametrize("catalog_only", [False, True])
def test_shared_onboarding_dispatches_first_release(app, m1, m2, monkeypatch, catalog_only):
    state = app.state
    settings = state.settings
    settings.shared_build_repository = "shared-owner/builds"
    settings.shared_build_repository_id = 203
    settings.shared_build_installation_id = 42
    git = m1["git"]
    catalog = m1["source"] / "locales/en.json"
    catalog.parent.mkdir()
    catalog.write_text('{"save": "Save"}')
    git("add", ".")
    git("commit", "-m", "Add locale")
    git("tag", "v1")
    head = git("rev-parse", "HEAD")

    def local_git(args, *, env, **options):
        return command_runner(
            [
                m1["source"].as_uri() if arg == "https://github.com/example/catalog.git" else arg
                for arg in args
            ],
            env={**env, "GIT_ALLOW_PROTOCOL": "file"},
            **options,
        )

    client = Mock()
    client.json.return_value = {"private": False, "full_name": "example/catalog"}
    client.network.egresses.return_value = [Mock(proxy=None)]
    monkeypatch.setattr(state.github, "client", lambda snapshot: client)
    monkeypatch.setattr("l10n_platform.application.project_service.verify_shared_workflows", Mock())
    with state.sessions.begin() as db:
        db.get(ResourcePool, m2["pool"]["id"]).project_id = None
        item = queue_onboarding(
            db,
            db.scalar(select(Admin)),
            RepositoryInspection(
                repository="example/catalog",
                default_branch="main",
                latest_tag=None if catalog_only else "v1",
                github_release_id=None if catalog_only else 1,
                source_sha=head,
                adapter_id="generic",
                catalogs=["locales/en.json"],
                platforms=[] if catalog_only else ["linux"],
            ),
            OnboardInput(repository="example/catalog", public=True),
            state.project_service,
        )
    pid = item["project_id"]
    assert state.project_service.step(item["operation_id"])
    runs = state.runs
    runs.artifact_store = state.artifact_store
    runs.release_source = UpstreamReleaseSource(
        state.sessions,
        state.github,
        settings,
        source_factory=partial(GitHttpsSource, runner=local_git),
    )
    delivery = runs.candidate_delivery = GithubCandidateDelivery(
        state.sessions, state.github, settings
    )
    linux = runs.hosted_builds["linux"] = ScheduledWindows(
        state.sessions,
        settings,
        state.github,
        delivery,
        runs.release_source,
        BuildService(state.sessions, state.artifact_store, settings),
        Mock(),
        platform="linux",
    )
    push_patch = Mock(return_value=("b" * 40, "refs/heads/l10nflow/candidate/test"))
    monkeypatch.setattr(GitHttpsSource, "push_patch", push_patch)

    def authorize(builder, source_ids, guard, **kwargs):
        guard()
        assert source_ids == set()
        assert builder.target.repository_id == 203
        return "shared-owner/builds", "token", {"workflow_id": 1}

    monkeypatch.setattr(WindowsBuild, "_authorize", authorize)
    assert Scheduler(state.sessions, settings, runs=runs).tick(now=100) == 1
    with state.sessions() as db:
        assert db.get(Operation, item["operation_id"]).phase == "BUILD_BRANCH_BOUND"
        schedule = db.get(ProjectSchedule, pid)
        assert schedule.state != "CONFIG_BLOCKED", schedule.reason
        assert delivery._source_binding(db, pid) is None
        parent = db.scalars(select(Run).where(Run.project_id == pid)).one()
        assert parent.state == "PENDING"
        assert parent.spec["source_head"] == head
        parent_id = parent.id

    assert runs.tick(maximum=1) == 1
    with state.sessions() as db:
        parent = db.get(Run, parent_id)
        assert parent.state == "SUCCEEDED", parent.error_code
        steps = {
            step.name: step
            for step in db.scalars(select(RunStep).where(RunStep.run_id == parent_id))
        }
        assert steps["EXTRACT"].state == "SUCCEEDED"
        if catalog_only:
            assert steps["PUBLISH_CATALOG"].result["state"] == "PUBLISHED"
            assert "locales/zh-CN.json" in parent.spec["rendered_catalogs"]
            push_patch.assert_not_called()
            return
        assert steps["COMMIT"].result["patch_lock"]["source_sha"] == head
        child_id = db.scalars(
            select(Run.id).where(Run.project_id == pid, Run.id != parent_id)
        ).one()

    assert runs.tick(maximum=1) == 1
    with state.sessions() as db:
        child = db.get(Run, child_id)
        assert child.state == "WAITING_RESOURCE", child.error_code
        submission = child.spec[linux.checkpoint_key]["submitted"]
        assert submission["repository_id"] == 203
        assert submission["patch_lock"]["patch_commit"] == "b" * 40
    assert push_patch.call_args.args[0] == "https://github.com/shared-owner/builds.git"


@pytest.mark.parametrize("metadata", [{}, {"operation_id": "creation-intent"}])
def test_freeze_patch_accepts_existing_private_build_repository(app, metadata):
    state = app.state
    delivery = GithubCandidateDelivery(state.sessions, state.github, state.settings)
    target = WindowsBuildRepository("example", "private-build", 500, 41, multi_platform=True)
    with state.sessions.begin() as db:
        project = Project(
            slug="private-patch",
            name="Private",
            adapter_id="t3code",
            owner="example",
            repo_name="mirror",
            upstream_url="https://github.com/example/upstream",
            platforms=["linux"],
            enabled=True,
            created_at=1,
            build_repository={**asdict(target), "installation_verified": True, **metadata},
        )
        db.add(project)
        db.flush()
        pid = project.id
    files = {"locales/zh-CN.json": "example"}
    result = delivery.freeze_patch(pid, "a" * 40, "b" * 40, 100, files, lambda: None)
    assert result["github_repo_id"] == 500
    assert json.loads(gzip.decompress(base64.b64decode(result["_translation_patch"]))) == files
    destination = result["_delivery_destination"]
    provisioner = WindowsRepositoryProvisioner(
        state.sessions, state.github, delivery, platform="linux"
    )
    assert provisioner.resolve(pid, destination, fence=lambda db: None) == target
    with state.sessions.begin() as db, pytest.raises(DomainError, match="CAPABILITY_MISSING"):
        state.runs.enqueue(db, Mock(), pid, "unused-pool")


def test_resume_shared_candidate_uses_legacy_binding_despite_new_shared_target(app, monkeypatch):
    state = app.state
    legacy = WindowsBuildRepository("example", "old-build", 501, 41)
    shared = WindowsBuildRepository(
        "shared", "builds", 203, 42, public=True, branch="projects/demo"
    )
    destination = ("old-binding", "example", "mirror", 999, "url", "connection", 41)
    now = int(time.time())
    with state.sessions.begin() as db:
        project = Project(
            slug="demo",
            name="Demo",
            adapter_id="t3code",
            owner="example",
            repo_name="mirror",
            upstream_url="https://github.com/example/upstream",
            platforms=["linux"],
            page_visibility="public",
            enabled=True,
            created_at=now,
            build_repository={**asdict(shared), "installation_verified": True},
            legacy_build_repositories={
                "linux": {
                    "owner": "example",
                    "name": "old-build",
                    "repository_id": 501,
                    "installation_id": 41,
                    "installation_verified": True,
                }
            },
        )
        db.add(project)
        db.flush()
        release = versioning.reserve(db, project.id, "linux")
        child = Run(
            project_id=project.id,
            kind="LOCALIZE",
            state="RUNNING",
            phase="LINUX_BUILD",
            spec={
                "shared_run_id": "parent",
                "candidate_destination": destination,
                "linux_build": {
                    "target": {
                        "owner": legacy.owner,
                        "name": legacy.name,
                        "repository_id": legacy.repository_id,
                        "installation_id": legacy.installation_id,
                        "public": False,
                    },
                    "version": release.version,
                    "expires_at": now + 300,
                },
            },
            lease_token=1,
            lease_expires_at=now + 300,
            created_by="scheduler",
            created_at=now,
            updated_at=now,
        )
        db.add(child)
        db.flush()
        child_id = child.id
    service = ScheduledWindows(
        state.sessions,
        state.settings,
        Mock(),
        Mock(),
        None,
        BuildService(state.sessions, state.artifact_store, state.settings),
        Mock(),
        platform="linux",
    )

    def authorize(builder, source_ids, guard, **kwargs):
        guard()
        assert builder.target == legacy
        assert source_ids == {999}
        return "example/old-build", "token", {"workflow_id": 1}

    monkeypatch.setattr(WindowsBuild, "_authorize", authorize)
    monkeypatch.setattr(state.runs, "_open_shared_candidate", lambda *args: nullcontext(Path(".")))
    push = Mock(return_value="refs/heads/l10nflow/candidate/test")
    monkeypatch.setattr(GitHttpsSource, "push_candidate", push)
    state.runs._stage_shared_actions(
        service,
        child_id,
        1,
        "linux",
        {"github_repo_id": 999, "candidate_sha": "b" * 40},
    )
    with state.sessions() as db:
        submitted = db.get(Run, child_id).spec["linux_build"]["submitted"]
        assert submitted["repository_id"] == 501
        assert submitted["candidate_sha"] == "b" * 40
    assert push.call_args.args[1] == "https://github.com/example/old-build.git"
