import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text

from l10n_platform.application.onboarding import queue_onboarding
from l10n_platform.application.windows_repository import WindowsRepositoryProvisioner
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.projects import OnboardInput, RepositoryInspection
from l10n_platform.storage.db import make_engine, migrate
from l10n_platform.storage.models import (
    Admin,
    Operation,
    OutboxRecord,
    Project,
    RepositoryBinding,
    ResourcePool,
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
