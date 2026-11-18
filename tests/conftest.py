import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from l10n_platform.main import create_app
from l10n_platform.settings import Settings
from l10n_platform.storage.db import migrate

pytest_plugins = ["m1_fixtures", "m2_fixtures", "m3_fixtures"]

BOOTSTRAP = "test-bootstrap-proof-for-isolated-tests-only"
PASSWORD = "testing-long-password-123"


@pytest.fixture
def app(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.sqlite'}",
        bootstrap_token=SecretStr(BOOTSTRAP),
        secure_cookies=True,
        web_dist=tmp_path / "web",
        master_key_file=tmp_path / "master.key",
        workspace_root=tmp_path / "workspaces",
        signing_key_file=tmp_path / "release-signing.pem",
        artifact_root=tmp_path / "artifacts",
        deploy_root=tmp_path / "deploy",
        public_base_url="https://downloads.example.test",
    )
    application = create_app(settings)
    migrate(application.state.engine)
    yield application
    application.state.engine.dispose()


@pytest.fixture
def client(app):
    with TestClient(app, base_url="https://testserver") as value:
        yield value


@pytest.fixture
def admin(client):
    response = client.post(
        "/api/admin/v1/setup",
        json={
            "login": "admin",
            "password": PASSWORD,
            "bootstrap_token": BOOTSTRAP,
        },
    )
    assert response.status_code == 201, response.text
    client.headers["X-CSRF-Token"] = response.json()["data"]["csrf_token"]
    return client


@pytest.fixture
def project(admin):
    response = admin.post(
        "/api/admin/v1/projects",
        json={
            "name": "T3 Code",
            "slug": "t3code",
            "owner": "test-owner",
            "upstream_url": "https://github.com/pingdotgg/t3code",
            "platforms": ["web"],
        },
    )
    assert response.status_code == 202, response.text
    return response.json()["data"]
