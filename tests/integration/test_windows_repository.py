from types import SimpleNamespace

import pytest

from l10n_platform.application.windows_repository import WindowsRepositoryProvisioner
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project


@pytest.mark.parametrize(
    "scenario", ["created", "lost_receipt", "name_conflict", "selected_installation"]
)
def test_windows_repository_provisions_once_and_never_adopts_foreign_repo(app, m1, scenario):
    project_id = m1["project"]["project_id"]
    connection = m1["connection_id"]
    fake = m1["fake"]
    if scenario == "lost_receipt":
        fake.unknown_create = True
    if scenario == "name_conflict":
        fake.repository = {"id": 444, "private": True, "description": "someone else's repo"}
    service = WindowsRepositoryProvisioner(
        app.state.sessions,
        app.state.github,
        SimpleNamespace(authorize_receipt=lambda db, project, destination: None),
    )
    destination = ("mirror-binding", "test-owner", "mirror", 100, "url", connection, 1)

    def resolve():
        return service.resolve(project_id, destination, fence=lambda db: None)

    if scenario == "name_conflict":
        with pytest.raises(DomainError) as caught:
            resolve()
        assert caught.value.code == "REPOSITORY_CONFLICT"
        assert fake.creations == 0
        with app.state.sessions() as db:
            assert db.get(Project, project_id).build_repository is None
        return
    if scenario == "lost_receipt":
        with pytest.raises(DomainError) as caught:
            resolve()
        assert caught.value.code == "NETWORK_UNAVAILABLE"
        with app.state.sessions() as db:
            pending = db.get(Project, project_id).build_repository
            assert "operation_id" in pending and "repository_id" not in pending
    if scenario == "selected_installation":
        fake.installation_access = False
        with pytest.raises(DomainError) as caught:
            resolve()
        assert caught.value.code == "WINDOWS_BUILD_REPOSITORY_ACCESS"
        with app.state.sessions() as db:
            record = db.get(Project, project_id).build_repository
            assert record["repository_id"] == 999
            assert not record.get("installation_verified")
        assert fake.creations == 1
        fake.installation_access = True
    first = resolve()
    assert first.repository_id == 999
    assert first.name.endswith(project_id[:12])
    assert fake.creations == 1 and fake.repository["visibility"] == "private"
    assert first.public is False
    android = WindowsRepositoryProvisioner(
        app.state.sessions, app.state.github, service.delivery, platform="android"
    )
    assert android.resolve(project_id, destination, fence=lambda db: None) == first
    assert resolve() == first
    assert fake.creations == 1
    with app.state.sessions() as db:
        assert db.get(Project, project_id).build_repository["repository_id"] == 999
        assert db.get(Project, project_id).build_repository["installation_verified"] is True
