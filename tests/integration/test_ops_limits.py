from pydantic import SecretStr

from l10n_platform.storage.db import SCHEMA_VERSION


def test_public_rate_limit_returns_429_with_retry_after(app, client):
    app.state.settings.public_rate_limit_per_minute = 2
    for _ in range(2):
        assert client.get("/api/public/v1/projects/missing").status_code == 404
    limited = client.get("/api/public/v1/projects/missing")
    assert limited.status_code == 429
    assert limited.json()["code"] == "RATE_LIMITED"
    assert int(limited.headers["retry-after"]) >= 0


def test_download_rate_limit_is_separate(app, client):
    app.state.settings.download_rate_limit_per_minute = 1
    assert client.get("/downloads/missing/x").status_code == 404
    assert client.get("/downloads/missing/x").status_code == 429


def test_metrics_endpoint_and_optional_token(app, client):
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "l10nflow_runs" in body
    assert "l10nflow_artifacts" in body
    assert SCHEMA_VERSION in body
    app.state.settings.metrics_token = SecretStr("metrics-secret")
    assert client.get("/metrics").status_code == 401
    authorized = client.get("/metrics", headers={"Authorization": "Bearer metrics-secret"})
    assert authorized.status_code == 200


def test_proxy_headers_ignored_by_default(app):
    from fastapi.testclient import TestClient

    app.state.settings.public_rate_limit_per_minute = 1
    with TestClient(app, base_url="https://testserver", client=("127.0.0.1", 50000)) as client:
        first = client.get(
            "/api/public/v1/projects/missing",
            headers={"X-Forwarded-For": "203.0.113.9"},
        )
        assert first.status_code == 404
        second = client.get(
            "/api/public/v1/projects/missing",
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert second.status_code == 429


def test_trusted_proxy_chain_uses_rightmost_untrusted(app):
    from fastapi.testclient import TestClient

    settings = app.state.settings
    settings.trust_proxy_headers = True
    settings.trusted_proxies = "127.0.0.1"
    app.state.trusted_proxies = settings.trusted_proxy_set()
    settings.public_rate_limit_per_minute = 1
    with TestClient(app, base_url="https://testserver", client=("127.0.0.1", 50000)) as client:
        headers = {"X-Forwarded-For": "203.0.113.9, 127.0.0.1"}
        assert client.get("/api/public/v1/projects/missing", headers=headers).status_code == 404
        assert client.get("/api/public/v1/projects/missing", headers=headers).status_code == 429
        other = client.get(
            "/api/public/v1/projects/missing",
            headers={"X-Forwarded-For": "203.0.113.10, 127.0.0.1"},
        )
        assert other.status_code == 404


def test_untrusted_direct_peer_cannot_spoof_forwarded_for(app):
    from fastapi.testclient import TestClient

    settings = app.state.settings
    settings.trust_proxy_headers = True
    settings.trusted_proxies = "127.0.0.1"
    app.state.trusted_proxies = settings.trusted_proxy_set()
    settings.public_rate_limit_per_minute = 1
    with TestClient(app, base_url="https://testserver", client=("198.51.100.7", 50000)) as client:
        headers = {"X-Forwarded-For": "203.0.113.9"}
        assert client.get("/api/public/v1/projects/missing", headers=headers).status_code == 404
        assert client.get("/api/public/v1/projects/missing", headers=headers).status_code == 429


def test_metrics_rejects_non_ascii_bearer_without_crashing(app, client):
    app.state.settings.metrics_token = SecretStr("metrics-secret")
    response = client.get("/metrics", headers={"Authorization": b"Bearer caf\xe9"})
    assert response.status_code == 401


def test_unhandled_error_keeps_trace_and_request_log(app, admin, project, caplog, monkeypatch):
    import logging

    def fail(*args, **kwargs):
        raise RuntimeError("sensitive-detail")

    monkeypatch.setattr(app.state.runs, "enqueue", fail)
    caplog.set_level(logging.INFO, logger="l10nflow.request")
    response = admin.post(
        f"/api/admin/v1/projects/{project['project_id']}/runs",
        json={"pool_id": "missing"},
    )
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert response.headers["X-Request-ID"]
    entries = [row for row in caplog.records if row.name == "l10nflow.request"]
    assert len(entries) == 1
    assert "status=500" in entries[0].getMessage()
    assert "sensitive-detail" not in caplog.text


def test_request_log_omits_query_and_health(app, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="l10nflow.request")
    with client_fixture(app) as client:
        assert client.get("/api/public/v1/projects/missing?token=secret").status_code == 404
        assert client.get("/health/live").status_code == 200
    entries = [row for row in caplog.records if row.name == "l10nflow.request"]
    assert len(entries) == 1
    message = entries[0].getMessage()
    assert "token" not in message and "?" not in message
    assert "/health/live" not in message


def client_fixture(app):
    from fastapi.testclient import TestClient

    return TestClient(app, base_url="https://testserver")


def test_malformed_proxy_chain_falls_back_to_direct(app):
    from fastapi.testclient import TestClient

    settings = app.state.settings
    settings.trust_proxy_headers = True
    settings.trusted_proxies = "127.0.0.1"
    app.state.trusted_proxies = settings.trusted_proxy_set()
    settings.public_rate_limit_per_minute = 1
    with TestClient(app, base_url="https://testserver", client=("127.0.0.1", 50000)) as client:
        first = client.get(
            "/api/public/v1/projects/missing",
            headers={"X-Forwarded-For": "203.0.113.9, not-an-ip"},
        )
        assert first.status_code == 404
        second = client.get(
            "/api/public/v1/projects/missing",
            headers={"X-Forwarded-For": "203.0.113.10, not-an-ip"},
        )
        assert second.status_code == 429
        long_chain = ", ".join(f"203.0.113.{index}" for index in range(1, 22))
        assert (
            client.get(
                "/api/public/v1/projects/missing",
                headers={"X-Forwarded-For": long_chain},
            ).status_code
            == 429
        )
