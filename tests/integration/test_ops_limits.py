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
