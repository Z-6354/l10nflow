import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from l10n_platform.adapters.github.client import GithubClient
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage import db as database
from l10n_platform.storage.models import Operation, RepositoryJob

PREFIX = "/api/admin/v1"


def enqueue(admin, m1, **headers):
    response = admin.post(
        f"{PREFIX}/projects/{m1['project']['project_id']}/repository",
        json={"connection_id": m1["connection_id"]},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    return response.json()["data"]["id"]


def test_push_success_before_local_failure_reuses_original_source_lock(admin, app, m1):
    factory = app.state.project_service.source_factory
    fail_once = [True]

    def interrupted_source(*args, **kwargs):
        source = factory(*args, **kwargs)
        original = source.import_and_verify

        def push(*args):
            refs = original(*args)
            if fail_once[0]:
                fail_once[0] = False
                raise DomainError("NETWORK_UNAVAILABLE", 503, "response lost", retryable=True)
            return refs

        source.import_and_verify = push
        return source

    app.state.project_service.source_factory = interrupted_source
    identity = enqueue(admin, m1)
    original_sha = m1["git"]("rev-parse", "main")
    app.state.project_service.step(identity)
    with app.state.sessions.begin() as db:
        job = db.get(RepositoryJob, identity)
        assert db.get(Operation, identity).state == "WAITING_NETWORK"
        original_lock = dict(job.source_snapshot)
        job.next_retry_at = 0
    (m1["source"] / "new.txt").write_text("upstream changed after push\n")
    m1["git"]("add", ".")
    m1["git"]("commit", "-m", "new upstream version")
    assert m1["git"]("rev-parse", "main") != original_sha
    app.state.project_service.step(identity)
    with app.state.sessions() as db:
        assert db.get(Operation, identity).state == "SUCCEEDED"
        assert db.get(RepositoryJob, identity).source_snapshot == original_lock
    assert m1["git"]("rev-parse", "main", cwd=m1["target"]) == original_sha
    assert m1["fake"].creations == 1


def test_enqueue_idempotency_survives_worker_claim(admin, app, m1):
    identity = enqueue(admin, m1, **{"Idempotency-Key": "one-repository-task"})
    token = app.state.project_service.claim(identity)
    repeated = enqueue(admin, m1, **{"Idempotency-Key": "one-repository-task"})
    assert identity == repeated
    with app.state.sessions() as db:
        job = db.get(RepositoryJob, identity)
        assert job.lease_token == token and job.attempts == 1


def test_expired_lease_cannot_record_late_failure(admin, app, m1):
    identity = enqueue(admin, m1)
    token = app.state.project_service.claim(identity)
    with app.state.sessions.begin() as db:
        db.get(RepositoryJob, identity).lease_expires_at = 0
    app.state.project_service.fail(identity, token, DomainError("SOURCE_CONFLICT", 409, "late"))
    with app.state.sessions() as db:
        assert db.get(Operation, identity).state == "RUNNING"
    assert app.state.project_service.claim(identity) > token


def test_retry_after_is_respected_and_forbidden_is_not_quota():
    with pytest.raises(DomainError) as limited:
        GithubClient.check(httpx.Response(429, headers={"Retry-After": "180"}))
    assert limited.value.retry_after == 180
    with pytest.raises(DomainError) as forbidden:
        GithubClient.check(httpx.Response(403))
    assert forbidden.value.code == "CAPABILITY_MISSING"
    assert not forbidden.value.retryable


def test_direct_configuration_does_not_override_required_proxy(admin, app, m1):
    routes = {
        purpose: {"mode": "direct", "profile_refs": []}
        for purpose in ("github", "models", "build_deps")
    }
    assert (
        admin.post(
            f"{PREFIX}/configs/network/revisions",
            headers={"If-Match": '"1"'},
            json={"schema_version": 1, "content": routes},
        ).status_code
        == 201
    )
    response = admin.post(f"{PREFIX}/github/authorize", json={"installation_id": 1})
    assert response.status_code == 409 and response.json()["code"] == "CONFIG_BLOCKED"
    assert not m1["fake"].calls


def test_unknown_network_profile_cannot_be_applied(admin):
    routes = {
        purpose: {"mode": "proxy_required", "profile_refs": ["unknown@1"]}
        for purpose in ("github", "models", "build_deps")
    }
    response = admin.post(
        f"{PREFIX}/configs/network/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": routes},
    )
    assert response.status_code == 503
    assert admin.get(f"{PREFIX}/configs/export?kind=network").json()["data"]["revision"] == 0


def test_migration_preserves_existing_m0_state(tmp_path):
    engine = database.make_engine(f"sqlite:///{tmp_path / 'upgrade.sqlite'}")
    config = Config()
    from pathlib import Path

    config.set_main_option("script_location", str(Path(database.__file__).parent / "migrations"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0001_initial")
        connection.execute(
            text(
                "INSERT INTO admins (id, login, password_hash, role) "
                "VALUES ('existing', 'operator', 'preserved-hash', 'admin')"
            )
        )
    database.migrate(engine)
    database.check_schema(engine)
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT password_hash FROM admins WHERE id='existing'")
            ).scalar()
            == "preserved-hash"
        )
        assert connection.execute(text("SELECT COUNT(*) FROM network_profiles")).scalar() == 0
    engine.dispose()
