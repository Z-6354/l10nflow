import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import GithubConnection, LeaseRecord, VaultSecret, new_id
from l10n_platform.storage.transactions import write_transaction

PREFIX = "/api/admin/v1"


def expire_user_token(app, identity):
    with write_transaction(app.state.sessions) as db:
        row = db.get(GithubConnection, identity)
        app.state.vault.revoke(db, row.secret_id)
        row.secret_id = app.state.vault.put(
            db,
            "github-user",
            identity,
            {
                "access_token": "expired",
                "refresh_token": "refresh-for-test",
                "refresh_expires_at": int(time.time()) + 9999,
            },
        )
        row.expires_at = 1
        return row.secret_id


def test_refresh_releases_sqlite_writer_and_singleflights_connection(admin, app, m1):
    identity = m1["connection_id"]
    previous_secret = expire_user_token(app, identity)
    with app.state.sessions() as db:
        snapshot = app.state.github.network_snapshot(db)
    original = m1["fake"].handle
    refresh_calls = []

    def handle(request):
        if request.url.path == "/login/oauth/access_token":
            refresh_calls.append(1)
            # Real independent writer, while the external refresh is in progress.
            with write_transaction(app.state.sessions) as db:
                db.execute(text("UPDATE system_state SET initialized=initialized WHERE id=1"))
            # A second process would observe the same persistent lease and never send OAuth twice.
            with pytest.raises(DomainError) as error:
                app.state.github.user_token(identity, snapshot)
            assert error.value.code == "CREDENTIAL_REFRESHING"
        return original(request)

    m1["fake"].handle = handle
    response = admin.post(
        f"{PREFIX}/github/connections/{identity}/preflight", json={"owner": "test-owner"}
    )
    assert response.status_code == 200, response.text
    assert refresh_calls == [1]
    with app.state.sessions() as db:
        row = db.get(GithubConnection, identity)
        assert row.secret_id != previous_secret and row.expires_at > int(time.time())
        assert db.get(VaultSecret, previous_secret).revoked_at
        assert db.scalar(select(LeaseRecord)).expires_at == 0


def test_revocation_during_remote_refresh_succeeds_and_late_token_is_discarded(admin, app, m1):
    identity = m1["connection_id"]
    previous_secret = expire_user_token(app, identity)
    original = m1["fake"].handle

    def handle(request):
        if request.url.path == "/login/oauth/access_token":
            with TestClient(
                app,
                base_url="https://testserver",
                cookies=dict(admin.cookies),
                headers={"X-CSRF-Token": admin.headers["X-CSRF-Token"]},
            ) as revoker:
                response = revoker.delete(f"{PREFIX}/github/connections/{identity}")
                assert response.status_code == 204
        return original(request)

    m1["fake"].handle = handle
    response = admin.post(
        f"{PREFIX}/github/connections/{identity}/preflight", json={"owner": "test-owner"}
    )
    assert response.status_code == 409 and response.json()["code"] == "CREDENTIAL_REVOKED"
    with app.state.sessions() as db:
        row = db.get(GithubConnection, identity)
        assert not row.enabled and row.secret_id == previous_secret
        assert db.get(VaultSecret, previous_secret).revoked_at
        assert db.scalar(select(LeaseRecord)).expires_at == 0


def test_late_refresh_cannot_replace_successor_lease_or_credential(admin, app, m1):
    identity = m1["connection_id"]
    previous_secret = expire_user_token(app, identity)
    original = m1["fake"].handle
    successor = new_id()

    def handle(request):
        if request.url.path == "/login/oauth/access_token":
            with write_transaction(app.state.sessions) as db:
                lease = db.scalar(select(LeaseRecord))
                lease.owner, lease.token = successor, lease.token + 1
                lease.expires_at = int(time.time()) + 300
        return original(request)

    m1["fake"].handle = handle
    response = admin.post(
        f"{PREFIX}/github/connections/{identity}/preflight", json={"owner": "test-owner"}
    )
    assert response.status_code == 409 and response.json()["code"] == "CREDENTIAL_REFRESHING"
    with app.state.sessions() as db:
        assert db.get(GithubConnection, identity).secret_id == previous_secret
        lease = db.scalar(select(LeaseRecord))
        assert lease.owner == successor and lease.token == 2 and lease.expires_at > int(time.time())
