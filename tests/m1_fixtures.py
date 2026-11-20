import json
import os
import subprocess
from functools import partial
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from l10n_platform.adapters.github.client import REQUIRED_PERMISSIONS
from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.network.client import NetworkClient
from l10n_platform.storage.models import GithubConnection, new_id

PREFIX = "/api/admin/v1"


class FakeGithub:
    def __init__(self):
        self.repository = None
        self.creations = 0
        self.unknown_create = False
        self.installation_access = True
        self.permission_overrides = {}
        self.calls = []
        self.on_create = lambda: None

    def handle(self, request):
        self.calls.append((request.method, str(request.url)))
        path = request.url.path
        if path == "/login/oauth/access_token":
            body = parse_qs(request.content.decode())
            assert body.get("client_secret") == ["test-client-secret"]
            return httpx.Response(
                200,
                json={
                    "access_token": "test-user-token",
                    "expires_in": 28800,
                    "refresh_token": "test-refresh-token",
                    "refresh_token_expires_in": 100000,
                },
            )
        if path == "/user":
            return httpx.Response(200, json={"login": "test-owner", "id": 101})
        if path == "/user/installations":
            return httpx.Response(200, json={"installations": [{"id": 1}]})
        if path == "/app/installations/1":
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "account": {"login": "test-owner", "type": "User"},
                    "permissions": REQUIRED_PERMISSIONS | self.permission_overrides,
                    "suspended_at": None,
                },
            )
        if path == "/app/installations/1/access_tokens":
            if not self.installation_access:
                return httpx.Response(404, json={"message": "Not Found"})
            payload = json.loads(request.content)
            return httpx.Response(
                201,
                json={
                    "token": "test-installation-token",
                    "permissions": payload.get("permissions", {}),
                },
            )
        if path == "/user/repos" and request.method == "POST":
            if self.repository:
                return httpx.Response(422, json={"message": "already exists"})
            body = json.loads(request.content)
            self.repository = {
                "id": 999,
                "full_name": f"test-owner/{body['name']}",
                "private": body["private"],
                "visibility": "private" if body["private"] else "public",
                "description": body["description"],
                "permissions": {"push": True, "admin": True},
                "default_branch": "main",
            }
            self.creations += 1
            self.on_create()
            if self.unknown_create:
                self.unknown_create = False
                raise httpx.ReadTimeout(
                    "connection lost after repository was created", request=request
                )
            return httpx.Response(201, json=self.repository)
        if path.startswith("/repos/test-owner/"):
            if not self.repository:
                return httpx.Response(404, json={"message": "Not Found"})
            if request.method == "PATCH":
                self.repository.update(json.loads(request.content))
            return httpx.Response(200, json=self.repository)
        if path == "/meta":
            return httpx.Response(200, json={"verifiable_password_authentication": True})
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(
                206, content=b"x" * 32, headers={"Content-Range": "bytes 0-31/100"}
            )
        raise AssertionError(f"Unexpected external request: {request.method} {path}")


@pytest.fixture
def m1(app, admin, project, tmp_path):
    app.state.vault.initialize(app.state.settings.master_key_file)
    settings = app.state.settings
    settings.github_app_id, settings.github_client_id = 42, "test-client-id"
    settings.github_client_secret = SecretStr("test-client-secret")
    settings.github_callback_url = "https://testserver/api/admin/v1/github/callback"
    settings.github_private_key_file = tmp_path / "app-key.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    settings.github_private_key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    settings.github_private_key_file.chmod(0o600)
    fake = FakeGithub()
    proxies = []

    def factory(**kwargs):
        proxies.append(kwargs.pop("proxy"))
        assert kwargs["trust_env"] is False and kwargs["verify"] is True
        assert kwargs["follow_redirects"] is False
        return httpx.Client(transport=httpx.MockTransport(fake.handle), **kwargs)

    def network(sessions, vault, snapshot):
        return NetworkClient(sessions, vault, snapshot, client_factory=factory)

    app.state.github.network_factory = network
    profile = admin.post(
        f"{PREFIX}/network/profiles",
        json={
            "name": "Test proxy",
            "type": "http_connect",
            "endpoint": "http://127.0.0.1:3128",
        },
    )
    assert profile.status_code == 201, profile.text
    profile = profile.json()["data"]
    routes = {
        name: {"mode": "proxy_required", "profile_refs": [profile["ref"]]}
        for name in ("github", "models", "build_deps")
    }
    response = admin.post(
        f"{PREFIX}/configs/network/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": routes},
    )
    assert response.status_code == 201, response.text
    connection_id = new_id()
    with app.state.sessions.begin() as db:
        from sqlalchemy import select

        from l10n_platform.storage.models import Admin

        actor = db.scalar(select(Admin))
        secret_id = app.state.vault.put(
            db, "github-user", connection_id, {"access_token": "test-user-token"}
        )
        db.add(
            GithubConnection(
                id=connection_id,
                admin_id=actor.id,
                login="test-owner",
                owner="test-owner",
                installation_id=1,
                secret_id=secret_id,
                capability_snapshot={},
            )
        )
    source = tmp_path / "official"
    source.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }

    def git(*args, cwd=source):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=git_env, check=True, text=True, capture_output=True
        ).stdout.strip()

    git("init", "-b", "main")
    (source / "LICENSE").write_text("MIT fixture license\n")
    git("add", ".")
    git("commit", "-m", "initial")
    git("tag", "v1.0.0")
    (source / "README.md").write_text("isolated upstream\n")
    git("add", ".")
    git("commit", "-m", "second")
    git("branch", "feature")
    target = tmp_path / "origin.git"
    fake.on_create = lambda: git("init", "--bare", str(target))
    commands = []

    def isolated_runner(args, *, cwd=None, env=None, timeout=300, guard=None):
        commands.append((list(args), dict(env)))
        translated = [
            source.as_uri()
            if arg == "https://github.com/pingdotgg/t3code"
            else target.as_uri()
            if arg == "https://github.com/test-owner/t3code-localization.git"
            else arg
            for arg in args
        ]
        # Test-only transport substitution. Production exposes no file-protocol switch.
        return command_runner(
            translated,
            cwd=cwd,
            env={**env, "GIT_ALLOW_PROTOCOL": "file"},
            timeout=timeout,
            guard=guard,
        )

    app.state.project_service.source_factory = partial(GitHttpsSource, runner=isolated_runner)
    return {
        "fake": fake,
        "connection_id": connection_id,
        "profile": profile,
        "proxies": proxies,
        "commands": commands,
        "source": source,
        "target": target,
        "git": git,
        "project": project,
    }
