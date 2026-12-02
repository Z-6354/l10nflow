import base64
import hashlib
import secrets
import time
from functools import partial
from urllib.parse import urlencode, urlsplit

from sqlalchemy import update

from l10n_platform.adapters.github.client import GithubClient
from l10n_platform.application.config_service import effective_config
from l10n_platform.domain.errors import DomainError
from l10n_platform.network.client import NetworkClient
from l10n_platform.network.resolver import freeze_route
from l10n_platform.security.auth import audit, hash_token
from l10n_platform.storage.models import (
    Admin,
    GithubConnection,
    LeaseRecord,
    OAuthState,
    SessionRecord,
    new_id,
)
from l10n_platform.storage.transactions import write_transaction

OAUTH_COOKIE = "l10nflow_oauth_browser"
CALLBACK_PATH = "/api/admin/v1/github/callback"


class GithubService:
    def __init__(self, sessions, vault, settings, *, network_factory=None):
        self.sessions, self.vault, self.settings = sessions, vault, settings
        self.network_factory = network_factory or partial(NetworkClient, settings=settings)

    def status(self):
        missing = [
            name
            for name in (
                "github_app_id",
                "github_client_id",
                "github_client_secret",
                "github_private_key_file",
                "github_callback_url",
            )
            if not getattr(self.settings, name)
        ]
        if self.settings.github_callback_url:
            url = urlsplit(self.settings.github_callback_url)
            if (
                url.path != CALLBACK_PATH
                or url.query
                or url.fragment
                or url.username
                or (
                    url.scheme != "https"
                    and not (
                        not self.settings.secure_cookies
                        and url.scheme == "http"
                        and url.hostname in ("localhost", "127.0.0.1")
                    )
                )
            ):
                missing.append("valid_callback_url")
        if (
            self.settings.github_private_key_file
            and not self.settings.github_private_key_file.is_file()
        ):
            missing.append("readable_app_private_key")
        return {
            "configured": not missing,
            "missing": missing,
            "callback_url": self.settings.github_callback_url,
            "secrets_ready": self.vault.ready(),
        }

    def require_configured(self):
        if not self.status()["configured"]:
            raise DomainError("GITHUB_CONFIG_INVALID", 409, "请先配置 GitHub App、回调与签名文件")
        if not self.vault.ready():
            self.vault.key()

    def network_snapshot(self, db, project_id=None):
        effective = effective_config(db, project_id)["network"]
        if not effective["content"]:
            raise DomainError("CONFIG_BLOCKED", 409, "请先保存 GitHub 网络出口策略")
        route = freeze_route(db, effective["content"])
        if self.settings.github_proxy_required and route["mode"] != "proxy_required":
            raise DomainError("CONFIG_BLOCKED", 409, "此部署要求 GitHub 必须使用批准的代理出口")
        route["config_revision_id"] = effective["revision_id"]
        return route

    def client(self, snapshot):
        network = self.network_factory(self.sessions, self.vault, snapshot)
        return GithubClient(network, settings=self.settings)

    def authorize(self, db, actor, installation_id):
        self.require_configured()
        self.network_snapshot(db)
        state, verifier, browser = (
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(48),
            secrets.token_urlsafe(32),
        )
        state_hash = hash_token(state)
        secret_id = self.vault.put(db, "oauth-verifier", state_hash, {"verifier": verifier})
        expires = int(time.time()) + self.settings.github_oauth_state_ttl_seconds
        db.add(
            OAuthState(
                state_hash=state_hash,
                session_hash=actor.session_hash,
                installation_id=installation_id,
                browser_hash=hash_token(browser),
                verifier_secret_id=secret_id,
                expires_at=expires,
            )
        )
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        url = (
            self.settings.github_web_base_url
            + "/login/oauth/authorize?"
            + urlencode(
                {
                    "client_id": self.settings.github_client_id,
                    "redirect_uri": self.settings.github_callback_url,
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
            )
        )
        audit(db, actor.id, "GITHUB_AUTHORIZATION_STARTED", "github")
        return {"url": url, "expires_at": expires}, browser

    def exchange(self, snapshot, fields):
        self.require_configured()
        network = self.network_factory(self.sessions, self.vault, snapshot)
        response = network.request(
            "POST",
            self.settings.github_web_base_url + "/login/oauth/access_token",
            data={
                "client_id": self.settings.github_client_id,
                "client_secret": self.settings.github_client_secret.get_secret_value(),
                **fields,
            },
            headers={"Accept": "application/json"},
        )
        GithubClient.check(response, settings=self.settings)
        try:
            body = response.json()
            if body.get("error") or not isinstance(body.get("access_token"), str):
                raise ValueError("invalid OAuth response")
        except (ValueError, AttributeError):
            raise DomainError("GITHUB_AUTH_FAILED", 409, "GitHub 授权失败，请重新连接") from None
        return body

    def callback(self, state, code, browser):
        self.require_configured()
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            row = db.get(OAuthState, hash_token(state))
            if (
                not row
                or row.consumed_at is not None
                or row.expires_at <= now
                or not browser
                or not secrets.compare_digest(row.browser_hash, hash_token(browser))
            ):
                raise DomainError("OAUTH_STATE_INVALID", 403, "GitHub 授权状态无效或已过期")
            session = db.get(SessionRecord, row.session_hash)
            admin = db.get(Admin, session.admin_id) if session else None
            if (
                not session
                or session.revoked_at
                or session.expires_at <= now
                or not admin
                or admin.disabled_at
            ):
                raise DomainError("UNAUTHENTICATED", 401, "发起授权的会话已失效")
            changed = db.execute(
                update(OAuthState)
                .where(OAuthState.state_hash == row.state_hash, OAuthState.consumed_at.is_(None))
                .values(consumed_at=now)
            ).rowcount
            if not changed:
                raise DomainError("OAUTH_STATE_INVALID", 403, "授权状态已使用")
            verifier = self.vault.resolve(
                db, row.verifier_secret_id, purpose="oauth-verifier", target=row.state_hash
            )["verifier"]
            self.vault.revoke(db, row.verifier_secret_id)
            installation_id, actor_id, session_hash = (
                row.installation_id,
                admin.id,
                row.session_hash,
            )
            snapshot = self.network_snapshot(db)
        result = self.exchange(
            snapshot,
            {
                "code": code,
                "redirect_uri": self.settings.github_callback_url,
                "code_verifier": verifier,
            },
        )
        client = self.client(snapshot)
        user = client.json("GET", "/user", result["access_token"])
        app_token = client.installation_token(self.settings)
        installation = client.json("GET", f"/app/installations/{installation_id}", app_token)
        owner = installation.get("account", {}).get("login")
        if not owner or not user.get("login"):
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "GitHub 授权身份无效")
        visible = client.pages("/user/installations", result["access_token"], field="installations")
        if installation_id not in {item["id"] for item in visible}:
            raise DomainError("CAPABILITY_MISSING", 409, "当前用户不可访问指定的 App 安装")
        identity = new_id()
        with write_transaction(self.sessions) as db:
            session = db.get(SessionRecord, session_hash)
            admin = db.get(Admin, actor_id)
            if session.revoked_at or session.expires_at <= int(time.time()) or admin.disabled_at:
                raise DomainError("UNAUTHENTICATED", 401, "发起授权的会话已失效")
            secret_id = self.vault.put(db, "github-user", identity, self.token_payload(result))
            expires = (
                int(time.time()) + int(result["expires_in"]) if result.get("expires_in") else None
            )
            db.add(
                GithubConnection(
                    id=identity,
                    admin_id=actor_id,
                    login=user["login"],
                    owner=owner,
                    installation_id=installation_id,
                    secret_id=secret_id,
                    expires_at=expires,
                    capability_snapshot={},
                )
            )
            audit(db, actor_id, "GITHUB_CONNECTED", identity)
        return identity

    @staticmethod
    def token_payload(result):
        return {
            "access_token": result["access_token"],
            "refresh_token": result.get("refresh_token"),
            "refresh_expires_at": int(time.time()) + int(result["refresh_token_expires_in"])
            if result.get("refresh_token_expires_in")
            else None,
        }

    def user_token(self, identity, snapshot):
        resource, owner, now = f"github-refresh:{identity}", new_id(), int(time.time())
        with write_transaction(self.sessions) as db:
            row = db.get(GithubConnection, identity)
            if not row or not row.enabled:
                raise DomainError("CREDENTIAL_REVOKED", 409, "GitHub 连接已撤销")
            value = self.vault.resolve(db, row.secret_id, purpose="github-user", target=row.id)
            if (
                row.expires_at is None
                or row.expires_at > now + self.settings.github_token_refresh_leeway_seconds
            ):
                return value["access_token"]
            if (
                not value.get("refresh_token")
                or not value.get("refresh_expires_at")
                or value["refresh_expires_at"] <= now
            ):
                raise DomainError("CREDENTIAL_REVOKED", 409, "GitHub 授权已过期，请重新连接")
            lease = db.get(LeaseRecord, resource)
            if lease and lease.expires_at > now:
                raise DomainError(
                    "CREDENTIAL_REFRESHING",
                    409,
                    "此连接正在刷新令牌，请稍后重试",
                    retryable=True,
                    retry_after=self.settings.github_refresh_retry_after_seconds,
                )
            token = lease.token + 1 if lease else 1
            if lease:
                lease.owner, lease.token, lease.expires_at = (
                    owner,
                    token,
                    now + self.settings.github_refresh_lease_seconds,
                )
            else:
                db.add(
                    LeaseRecord(
                        resource_key=resource,
                        owner=owner,
                        token=token,
                        expires_at=now + self.settings.github_refresh_lease_seconds,
                    )
                )
            expected_secret = row.secret_id
            audit(
                db,
                "credential-broker",
                "GITHUB_REFRESH_STARTED",
                identity,
                details={"lease_token": token},
            )
        # The remote OAuth request happens after the short lease transaction commits.
        try:
            result = self.exchange(
                snapshot, {"grant_type": "refresh_token", "refresh_token": value["refresh_token"]}
            )
            refreshed = self.token_payload(result)
            expires_at = int(time.time()) + int(
                result.get("expires_in", self.settings.github_token_default_ttl_seconds)
            )
        except DomainError as error:
            with write_transaction(self.sessions) as db:
                lease = db.get(LeaseRecord, resource)
                if lease and lease.owner == owner and lease.token == token:
                    lease.expires_at = 0
                audit(
                    db,
                    "credential-broker",
                    "GITHUB_REFRESH_FAILED",
                    identity,
                    details={
                        "lease_token": token,
                        "code": error.code,
                        "unknown_outcome": error.retryable,
                    },
                )
            raise
        except (ValueError, TypeError):
            with write_transaction(self.sessions) as db:
                lease = db.get(LeaseRecord, resource)
                if lease and lease.owner == owner and lease.token == token:
                    lease.expires_at = 0
                audit(
                    db,
                    "credential-broker",
                    "GITHUB_REFRESH_FAILED",
                    identity,
                    details={"lease_token": token, "code": "GITHUB_RESPONSE_INVALID"},
                )
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "GitHub 刷新响应格式无效") from None
        failure = None
        with write_transaction(self.sessions) as db:
            lease = db.get(LeaseRecord, resource)
            row = db.get(GithubConnection, identity)
            owns_lease = bool(lease and lease.owner == owner and lease.token == token)
            if not row or not row.enabled or row.secret_id != expected_secret:
                failure = DomainError("CREDENTIAL_REVOKED", 409, "刷新期间连接已撤销或发生变更")
            elif not owns_lease or lease.expires_at <= int(time.time()):
                failure = DomainError(
                    "CREDENTIAL_REFRESHING",
                    409,
                    "刷新租约已被接管，请稍后重试",
                    retryable=True,
                    retry_after=self.settings.github_refresh_retry_after_seconds,
                )
            if owns_lease:
                lease.expires_at = 0
            if failure:
                audit(
                    db,
                    "credential-broker",
                    "LATE_GITHUB_REFRESH_IGNORED",
                    identity,
                    details={"lease_token": token, "code": failure.code},
                )
            else:
                self.vault.revoke(db, expected_secret)
                row.secret_id = self.vault.put(db, "github-user", identity, refreshed)
                row.expires_at = expires_at
                audit(
                    db,
                    "credential-broker",
                    "GITHUB_REFRESH_COMPLETED",
                    identity,
                    details={"lease_token": token},
                )
        if failure:
            raise failure
        return refreshed["access_token"]

    def preflight(self, identity, owner, snapshot=None):
        with self.sessions() as db:
            row = db.get(GithubConnection, identity)
            if not row or not row.enabled:
                raise DomainError("CREDENTIAL_REVOKED", 409, "GitHub 连接已撤销")
            installation_id = row.installation_id
            snapshot = snapshot or self.network_snapshot(db)
        client = self.client(snapshot)
        token = self.user_token(identity, snapshot)
        report = client.preflight(
            token, client.installation_token(self.settings), installation_id, owner
        )
        with write_transaction(self.sessions) as db:
            row = db.get(GithubConnection, identity)
            if not row.enabled:
                raise DomainError("CREDENTIAL_REVOKED", 409, "GitHub 连接已撤销")
            row.capability_snapshot = report
        return report
