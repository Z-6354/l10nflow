import base64
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from l10n_platform.application.github_service import OAUTH_COOKIE
from l10n_platform.domain.errors import DomainError
from l10n_platform.network.client import NetworkClient
from l10n_platform.network.resolver import Egress, validate_destination
from l10n_platform.storage.models import GithubConnection, OAuthState, VaultSecret

PREFIX = "/api/admin/v1"


def test_oauth_callback_uses_browser_binding_without_admin_cookie(admin, app, m1):
    response = admin.post(f"{PREFIX}/github/authorize", json={"installation_id": 1})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    query = parse_qs(urlsplit(data["url"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert "test-client-secret" not in response.text
    assert "SameSite=lax" in response.headers["set-cookie"]
    assert "HttpOnly" in response.headers["set-cookie"]
    browser = admin.cookies.get(OAUTH_COOKIE)
    # Strict admin cookies aren't sent on cross-site redirects; use the dedicated proof.
    admin.cookies.clear()
    admin.cookies.set(
        OAUTH_COOKIE, browser, domain="testserver.local", path="/api/admin/v1/github/callback"
    )
    response = admin.get(
        f"{PREFIX}/github/callback",
        params={"state": query["state"][0], "code": "test-code"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/admin?github=connected"
    with app.state.sessions() as db:
        connections = list(db.scalars(select(GithubConnection)))
        assert len(connections) == 2
        assert db.scalar(select(OAuthState)).consumed_at is not None
        assert all("test-user-token" not in s.ciphertext for s in db.scalars(select(VaultSecret)))
    replay = admin.get(
        f"{PREFIX}/github/callback",
        params={"state": query["state"][0], "code": "test-code"},
        follow_redirects=False,
    )
    assert replay.status_code == 403


def test_oauth_wrong_browser_and_revoked_session_are_rejected(admin, app, m1):
    data = admin.post(f"{PREFIX}/github/authorize", json={"installation_id": 1}).json()["data"]
    state = parse_qs(urlsplit(data["url"]).query)["state"][0]
    browser = admin.cookies.get(OAUTH_COOKIE)
    admin.cookies.delete(
        OAUTH_COOKIE, domain="testserver.local", path="/api/admin/v1/github/callback"
    )
    bad = admin.get(
        f"{PREFIX}/github/callback",
        params={"state": state, "code": "test-code"},
        follow_redirects=False,
    )
    assert bad.status_code == 403
    admin.cookies.set(
        OAUTH_COOKIE, browser, domain="testserver.local", path="/api/admin/v1/github/callback"
    )
    assert admin.delete(f"{PREFIX}/session").status_code == 204
    revoked = admin.get(
        f"{PREFIX}/github/callback",
        params={"state": state, "code": "test-code"},
        follow_redirects=False,
    )
    assert revoked.status_code == 401
    assert m1["fake"].calls == []


def test_missing_github_configuration_is_explicit(admin):
    response = admin.get(f"{PREFIX}/github/status")
    assert response.status_code == 200
    assert not response.json()["data"]["configured"]
    assert admin.post(f"{PREFIX}/github/authorize", json={"installation_id": 1}).status_code == 409


def test_preflight_and_revocation_do_not_expose_credentials(admin, app, m1):
    identity = m1["connection_id"]
    response = admin.post(
        f"{PREFIX}/github/connections/{identity}/preflight", json={"owner": "test-owner"}
    )
    assert response.status_code == 200 and response.json()["data"]["ready"]
    listing = admin.get(f"{PREFIX}/github/connections")
    assert "test-user-token" not in listing.text and "secret_id" not in listing.text
    assert admin.delete(f"{PREFIX}/github/connections/{identity}").status_code == 204
    revoked = admin.post(
        f"{PREFIX}/github/connections/{identity}/preflight", json={"owner": "test-owner"}
    )
    assert revoked.status_code == 409


def test_user_token_refresh_persists_rotated_encrypted_token(admin, app, m1):
    identity = m1["connection_id"]
    with app.state.sessions.begin() as db:
        row = db.get(GithubConnection, identity)
        old = row.secret_id
        app.state.vault.revoke(db, old)
        row.secret_id = app.state.vault.put(
            db,
            "github-user",
            identity,
            {
                "access_token": "expired",
                "refresh_token": "old-refresh",
                "refresh_expires_at": int(time.time()) + 999,
            },
        )
        row.expires_at = 1
        replaced = row.secret_id
    assert (
        admin.post(
            f"{PREFIX}/github/connections/{identity}/preflight", json={"owner": "test-owner"}
        ).status_code
        == 200
    )
    with app.state.sessions() as db:
        row = db.get(GithubConnection, identity)
        assert row.secret_id != replaced and row.expires_at > int(time.time())
        assert db.get(VaultSecret, replaced).revoked_at


def test_proxy_auth_encrypted_and_revision_snapshot_immutable(admin, app, m1):
    password = "proxy-password-never-in-responses"
    body = {
        "name": "Authenticated",
        "type": "http_connect",
        "endpoint": "http://127.0.0.1:8888",
        "auth": {"username": "proxy-user", "password": password},
    }
    response = admin.post(f"{PREFIX}/network/profiles", json=body)
    assert response.status_code == 201, response.text
    view = response.json()["data"]
    assert view["authenticated"] and password not in response.text
    assert password not in admin.get(f"{PREFIX}/network/profiles").text
    old = {"mode": "proxy_required", "profiles": [{"id": view["id"], "revision": 1}]}
    network = NetworkClient(app.state.sessions, app.state.vault, old)
    assert "proxy-user:" in network.egresses()[0].proxy
    body["endpoint"] = "http://127.0.0.1:9999"
    second = admin.post(
        f"{PREFIX}/network/profiles/{view['id']}/revisions", json=body, headers={"If-Match": '"1"'}
    )
    assert second.status_code == 201
    assert network.egresses()[0].proxy.endswith(":8888")
    assert (
        admin.post(
            f"{PREFIX}/network/profiles/{view['id']}/revisions",
            json=body,
            headers={"If-Match": '"1"'},
        ).status_code
        == 412
    )
    assert admin.post(f"{PREFIX}/network/profiles/{view['id']}/disable").status_code == 200
    with pytest.raises(DomainError) as error:
        network.egresses()
    assert error.value.code == "NETWORK_UNAVAILABLE"
    with app.state.sessions() as db:
        assert all(password not in row.ciphertext for row in db.scalars(select(VaultSecret)))


def test_network_probe_reports_real_checks_and_rate_limits(admin, app, m1):
    identity = m1["profile"]["id"]
    response = admin.post(f"{PREFIX}/network/profiles/{identity}/probe")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["checks"] == {
        "github_api": True,
        "download": True,
        "range": True,
    }
    assert response.json()["data"]["state"] == "HEALTHY"
    assert admin.post(f"{PREFIX}/network/profiles/{identity}/probe").status_code == 429


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_network_client_decodes_supported_streaming_encodings(encoding):
    import gzip
    import zlib

    encode = gzip.compress if encoding == "gzip" else zlib.compress
    payload = b'{"ok":true}'

    def factory(**kwargs):
        kwargs.pop("proxy")

        def handle(request):
            if request.headers.get("range"):
                return httpx.Response(
                    206,
                    headers={"Content-Encoding": encoding, "Content-Range": "bytes 0-31/100"},
                    stream=httpx.ByteStream(encode(b"x" * 32)),
                )
            compressed = encode(payload)
            return httpx.Response(
                200,
                headers={"Content-Encoding": encoding, "Content-Length": str(len(compressed))},
                stream=httpx.ByteStream(compressed),
            )

        return httpx.Client(transport=httpx.MockTransport(handle), **kwargs)

    client = NetworkClient(None, None, {}, client_factory=factory)
    client.egresses = lambda: [Egress("http://127.0.0.1:1111", 10, "first")]
    response = client.request("GET", "https://api.github.com/meta")
    assert response.content == payload
    assert "content-encoding" not in response.headers
    assert response.headers["content-length"] == str(len(payload))
    with pytest.raises(DomainError) as error:
        client.request("GET", "https://api.github.com/meta", headers={"Range": "bytes=0-31"})
    assert error.value.code == "UPSTREAM_ENCODING"


@pytest.mark.parametrize("encoding", ["unsupported", "gzip, unsupported", "gzip, deflate"])
def test_network_client_rejects_unsupported_encodings_before_reading(encoding):
    class UnreadableStream(httpx.ByteStream):
        def __iter__(self):
            raise AssertionError("unsupported encoding must be rejected before reading")

    def handle(request):
        return httpx.Response(
            200,
            headers={"Content-Encoding": encoding},
            stream=UnreadableStream(b"opaque bytes"),
        )

    def factory(**kwargs):
        kwargs.pop("proxy")
        return httpx.Client(transport=httpx.MockTransport(handle), **kwargs)

    client = NetworkClient(None, None, {}, client_factory=factory)
    client.egresses = lambda: [Egress("http://127.0.0.1:1111", 10, "first")]
    with pytest.raises(DomainError) as error:
        client.request("GET", "https://api.github.com/meta")
    assert error.value.code == "UPSTREAM_ENCODING"


def test_approved_proxy_fallback_without_environment_or_direct(monkeypatch):
    attempts = []
    monkeypatch.setenv("HTTPS_PROXY", "http://unapproved.invalid:7777")

    def factory(**kwargs):
        proxy = kwargs.pop("proxy")
        attempts.append(proxy)
        assert (
            kwargs["trust_env"] is False
            and kwargs["follow_redirects"] is False
            and kwargs["verify"] is True
        )

        def handle(request):
            # Range probes must not receive gzip; partial bodies cannot be decoded.
            assert request.headers["accept-encoding"] == "identity"
            if proxy.endswith(":1111"):
                raise httpx.ConnectError("proxy failed", request=request)
            return httpx.Response(200, json={"ok": True})

        return httpx.Client(transport=httpx.MockTransport(handle), **kwargs)

    client = NetworkClient(None, None, {}, client_factory=factory)
    client.egresses = lambda: [
        Egress("http://127.0.0.1:1111", 10, "first"),
        Egress("http://127.0.0.1:2222", 10, "second"),
    ]
    assert client.request("GET", "https://api.github.com/meta").status_code == 200
    assert attempts == ["http://127.0.0.1:1111", "http://127.0.0.1:2222"]
    attempts.clear()
    with pytest.raises(DomainError):
        client.request("POST", "https://api.github.com/user/repos", json={})
    assert attempts == ["http://127.0.0.1:1111"]


def test_credentials_are_not_forwarded_on_redirects():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://attacker.invalid/token"})

    def factory(**kwargs):
        kwargs.pop("proxy")
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    client = NetworkClient(None, None, {}, client_factory=factory)
    client.egresses = lambda: [Egress(None, 10, None)]
    assert (
        client.request("GET", "https://api.github.com/user", token="private-token").status_code
        == 302
    )
    assert len(calls) == 1 and calls[0].headers["authorization"] == "Bearer private-token"
    with pytest.raises(DomainError):
        client.request("GET", "https://raw.githubusercontent.com/file", token="private-token")


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com/meta",
        "https://api.github.com.attacker.invalid/x",
        "https://user:pass@api.github.com/x",
        "https://127.0.0.1/x",
        "https://api.github.com:444/x",
        "https://github.com/arbitrary",
    ],
)
def test_unapproved_destination_rejected(url):
    with pytest.raises(DomainError):
        validate_destination(url)


def test_vault_purpose_binding_tampering_permissions_and_revocation(app):
    vault = app.state.vault
    vault.initialize(app.state.settings.master_key_file)
    with app.state.sessions.begin() as db:
        identity = vault.put(db, "proxy", "target", {"password": "keep-private"})
        assert (
            vault.resolve(db, identity, purpose="proxy", target="target")["password"]
            == "keep-private"
        )
        with pytest.raises(DomainError):
            vault.resolve(db, identity, purpose="github-user", target="target")
        row = db.get(VaultSecret, identity)
        blob = bytearray(base64.b64decode(row.ciphertext))
        blob[-1] ^= 1
        row.ciphertext = base64.b64encode(blob).decode()
        db.flush()
        with pytest.raises(DomainError) as error:
            vault.resolve(db, identity, purpose="proxy", target="target")
        assert error.value.code == "SECRETS_UNAVAILABLE"
        vault.revoke(db, identity)
        with pytest.raises(DomainError) as error:
            vault.resolve(db, identity, purpose="proxy", target="target")
        assert error.value.code == "CREDENTIAL_REVOKED"
    app.state.settings.master_key_file.chmod(0o644)
    assert not vault.ready()
    with pytest.raises(FileExistsError):
        vault.initialize(app.state.settings.master_key_file)


def test_network_client_uses_explicit_timeout():
    seen = {}

    def factory(**kwargs):
        seen["timeout"] = kwargs["timeout"]
        kwargs.pop("proxy")
        return httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
            **kwargs,
        )

    client = NetworkClient(None, None, {}, client_factory=factory)
    client.egresses = lambda: [Egress(None, 20, None)]
    assert client.request("GET", "https://api.github.com/meta", timeout=120).status_code == 200
    assert seen["timeout"].read == 120
    assert seen["timeout"].connect == 10
