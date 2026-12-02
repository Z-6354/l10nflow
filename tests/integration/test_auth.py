from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from sqlalchemy import select

from l10n_platform.security.auth import hash_token
from l10n_platform.storage.models import Admin, SessionRecord

PROOF = "test-bootstrap-proof-for-isolated-tests-only"
PASSWORD = "testing-long-password-123"
PREFIX = "/api/admin/v1"


def test_setup_requires_proof_and_closes_once(client, admin):
    again = client.post(
        f"{PREFIX}/setup",
        json={
            "login": "other",
            "password": PASSWORD,
            "bootstrap_token": PROOF,
        },
    )
    assert again.status_code == 409
    assert client.get(f"{PREFIX}/setup/status").json()["data"] == {
        "initialized": True,
        "bootstrap_available": False,
    }


def test_wrong_setup_proof_and_no_reflection(client):
    proof = "wrong-bootstrap-proof-not-to-reflect"
    response = client.post(
        f"{PREFIX}/setup",
        json={
            "login": "admin",
            "password": PASSWORD,
            "bootstrap_token": proof,
        },
    )
    assert response.status_code == 403
    assert proof not in response.text and PASSWORD not in response.text
    assert response.headers["content-type"] == "application/problem+json"


def test_concurrent_setup_exactly_one_winner(app):
    def initialize(index):
        with TestClient(app, base_url="https://testserver") as client:
            return client.post(
                f"{PREFIX}/setup",
                json={
                    "login": f"admin{index}",
                    "password": PASSWORD,
                    "bootstrap_token": PROOF,
                },
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(initialize, range(2))) == [201, 409]
    with app.state.sessions() as db:
        assert len(list(db.scalars(select(Admin)))) == 1


def test_session_cookie_csrf_and_logout(admin, app):
    cookie = admin.cookies.get(app.state.settings.session_cookie_name)
    with app.state.sessions() as db:
        session = db.get(SessionRecord, hash_token(cookie))
        assert session.id_hash != cookie
        assert session.csrf_hash != admin.headers["X-CSRF-Token"]
        assert db.scalar(select(Admin)).password_hash.startswith("$argon2id$")
    admin.headers.pop("X-CSRF-Token")
    assert (
        admin.post(
            f"{PREFIX}/configs/validate",
            json={
                "kind": "translation",
                "schema_version": 1,
                "content": {},
            },
        ).status_code
        == 403
    )
    restored = admin.get(f"{PREFIX}/session")
    admin.headers["X-CSRF-Token"] = restored.json()["data"]["csrf_token"]
    assert admin.delete(f"{PREFIX}/session").status_code == 204
    assert admin.get(f"{PREFIX}/projects").status_code == 401


def test_secure_cookie_and_unauthenticated_access(client):
    assert client.get(f"{PREFIX}/projects").status_code == 401
    response = client.post(
        f"{PREFIX}/setup",
        json={
            "login": "admin",
            "password": PASSWORD,
            "bootstrap_token": PROOF,
        },
    )
    cookie = response.headers["set-cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert response.headers["cache-control"] == "no-store"


def test_expired_session(admin, app):
    with app.state.sessions.begin() as db:
        db.get(
            SessionRecord, hash_token(admin.cookies.get(app.state.settings.session_cookie_name))
        ).expires_at = 1
    assert admin.get(f"{PREFIX}/session").status_code == 401


def test_login_rate_limit_persisted(admin, app):
    for _ in range(10):
        response = admin.post(f"{PREFIX}/sessions", json={"login": "admin", "password": "bad"})
        assert response.status_code == 401
    response = admin.post(f"{PREFIX}/sessions", json={"login": "admin", "password": PASSWORD})
    assert response.status_code == 429
    with TestClient(app, base_url="https://testserver") as second:
        assert (
            second.post(
                f"{PREFIX}/sessions",
                json={
                    "login": "admin",
                    "password": PASSWORD,
                },
            ).status_code
            == 429
        )


def test_bootstrap_expiration(client, app):
    app.state.bootstrap_available = lambda: False
    response = client.post(
        f"{PREFIX}/setup",
        json={
            "login": "admin",
            "password": PASSWORD,
            "bootstrap_token": PROOF,
        },
    )
    assert response.status_code == 403


def test_validation_never_echoes_password(client):
    response = client.post(
        f"{PREFIX}/setup",
        json={
            "login": "x",
            "password": "sensitive",
            "bootstrap_token": PROOF,
        },
    )
    assert response.status_code == 422
    assert "sensitive" not in response.text and PROOF not in response.text


def test_successful_login_and_session_restoration(admin):
    assert admin.delete(f"{PREFIX}/session").status_code == 204
    login = admin.post(f"{PREFIX}/sessions", json={"login": "admin", "password": PASSWORD})
    assert login.status_code == 201
    assert (
        admin.get(f"{PREFIX}/session").json()["data"]["csrf_token"]
        == login.json()["data"]["csrf_token"]
    )
