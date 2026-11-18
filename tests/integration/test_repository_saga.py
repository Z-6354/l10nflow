from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    AuditEvent,
    Operation,
    OutboxRecord,
    RepositoryBinding,
    RepositoryJob,
)

PREFIX = "/api/admin/v1"


def queue(admin, m1):
    response = admin.post(
        f"{PREFIX}/projects/{m1['project']['project_id']}/repository",
        json={"connection_id": m1["connection_id"]},
    )
    assert response.status_code == 202, response.text
    return response.json()["data"]["id"]


def reset_retry(app, identity):
    with app.state.sessions.begin() as db:
        db.get(RepositoryJob, identity).next_retry_at = 0


def test_private_creation_real_git_history_and_refs(admin, app, m1):
    identity = queue(admin, m1)
    assert m1["fake"].creations == 0
    assert app.state.project_service.step(identity)
    result = admin.get(f"{PREFIX}/operations/{identity}").json()["data"]
    assert result["state"] == "SUCCEEDED", result
    assert result["repository"]["github_repo_id"] == 999
    assert result["repository"]["source_digest"].startswith("sha256:")
    assert len(result["repository"]["verified_refs"]) == 3
    assert m1["git"]("rev-parse", "main", cwd=m1["target"]) == m1["git"]("rev-parse", "main")
    assert m1["git"]("show", "main:LICENSE", cwd=m1["target"]) == "MIT fixture license"
    assert m1["git"]("rev-list", "--count", "main", cwd=m1["target"]) == "2"
    assert m1["fake"].creations == 1
    assert app.state.project_service.step(identity) is False
    assert all(proxy == "http://127.0.0.1:3128" for proxy in m1["proxies"])
    for args, env in m1["commands"]:
        assert "--force" not in args and "--mirror" not in args
        assert not any(
            "test-user-token" in part or "test-installation-token" in part for part in args
        )
        assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_ALLOW_PROTOCOL"] == "https"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    with app.state.sessions() as db:
        assert db.scalar(select(OutboxRecord)).state == "CONFIRMED"


def test_create_timeout_reconciles_same_repo_without_second_creation(admin, app, m1):
    m1["fake"].unknown_create = True
    identity = queue(admin, m1)
    app.state.project_service.step(identity)
    first = admin.get(f"{PREFIX}/operations/{identity}").json()["data"]
    assert first["state"] == "WAITING_NETWORK"
    assert m1["fake"].creations == 1
    with app.state.sessions() as db:
        assert db.scalar(select(OutboxRecord)).state == "UNKNOWN_OUTCOME"
    reset_retry(app, identity)
    app.state.project_service.step(identity)
    second = admin.get(f"{PREFIX}/operations/{identity}").json()["data"]
    assert second["state"] == "SUCCEEDED", second
    assert second["attempts"] == 2
    assert m1["fake"].creations == 1
    with app.state.sessions() as db:
        events = list(
            db.scalars(select(AuditEvent).where(AuditEvent.event == "REPOSITORY_ATTEMPT_FAILED"))
        )
        assert events[0].redacted_json["code"] == "NETWORK_UNAVAILABLE"


def test_existing_same_name_is_never_adopted(admin, app, m1):
    m1["fake"].repository = {
        "id": 55,
        "full_name": "test-owner/t3code-localization",
        "private": True,
        "description": "someone else's repository",
    }
    identity = queue(admin, m1)
    app.state.project_service.step(identity)
    result = admin.get(f"{PREFIX}/operations/{identity}").json()["data"]
    assert result["state"] == "FAILED" and result["code"] == "REPOSITORY_CONFLICT"
    assert m1["fake"].creations == 0
    with app.state.sessions() as db:
        assert db.scalar(select(RepositoryBinding)) is None
        assert db.scalar(select(OutboxRecord)) is None


def test_missing_installation_coverage_preserves_created_repo_and_recovers(admin, app, m1):
    m1["fake"].installation_access = False
    identity = queue(admin, m1)
    app.state.project_service.step(identity)
    result = admin.get(f"{PREFIX}/operations/{identity}").json()["data"]
    assert result["state"] == "CONFIG_BLOCKED", result
    assert result["repository"]["github_repo_id"] == 999
    assert not result["repository"]["verified_refs"]
    assert m1["commands"] == []  # No expensive clone until installation coverage is confirmed.
    m1["fake"].installation_access = True
    reset_retry(app, identity)
    app.state.project_service.step(identity)
    assert admin.get(f"{PREFIX}/operations/{identity}").json()["data"]["state"] == "SUCCEEDED"
    assert m1["fake"].creations == 1


def test_permissions_block_before_creating(admin, app, m1):
    m1["fake"].permission_overrides = {"workflows": "read"}
    identity = queue(admin, m1)
    app.state.project_service.step(identity)
    result = admin.get(f"{PREFIX}/operations/{identity}").json()["data"]
    assert result["state"] == "CONFIG_BLOCKED" and result["code"] == "CAPABILITY_MISSING"
    assert m1["fake"].creations == 0


def test_atomic_claim_and_stale_fencing(admin, app, m1):
    identity = queue(admin, m1)
    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(lambda _: app.state.project_service.claim(identity), range(2)))
    winners = [value for value in claims if value is not None]
    assert len(winners) == 1
    previous = winners[0]
    with app.state.sessions.begin() as db:
        db.get(RepositoryJob, identity).lease_expires_at = 0
    successor = app.state.project_service.claim(identity)
    assert successor > previous
    app.state.project_service.fail(identity, previous, DomainError("SOURCE_CONFLICT", 409, "late"))
    with app.state.sessions() as db:
        assert db.get(Operation, identity).state == "RUNNING"
        assert db.get(RepositoryJob, identity).lease_token == successor


def test_revocation_invalidates_active_job(admin, app, m1):
    identity = queue(admin, m1)
    token = app.state.project_service.claim(identity)
    assert admin.delete(f"{PREFIX}/github/connections/{m1['connection_id']}").status_code == 204
    app.state.project_service.fail(identity, token, DomainError("SOURCE_CONFLICT", 409, "late"))
    with app.state.sessions() as db:
        assert db.get(Operation, identity).code == "CREDENTIAL_REVOKED"
        assert db.get(RepositoryJob, identity).request_cancelled
    assert not app.state.project_service.step(identity)
    assert m1["fake"].creations == 0
