from datetime import datetime

import jwt

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

REQUIRED_PERMISSIONS = {
    "administration": "write",
    "contents": "write",
    "actions": "write",
    "workflows": "write",
}


class GithubClient:
    def __init__(self, network, base_url=None, *, settings: Settings | None = None):
        self.network = network
        self.settings = settings if settings is not None else Settings()
        self.base_url = (base_url or self.settings.github_api_base_url).rstrip("/")

    def request(self, method, path, token, *, headers=None, **kwargs):
        if not path.startswith("/") or path.startswith("//"):
            raise DomainError("DESTINATION_DENIED", 422, "GitHub API 路径无效")
        return self.network.request(
            method,
            self.base_url + path,
            token=token,
            headers={"X-GitHub-Api-Version": self.settings.github_api_version, **(headers or {})},
            **kwargs,
        )

    def json(self, method, path, token, *, body=None, missing_ok=False, maximum_bytes=None):
        options = {"maximum_bytes": maximum_bytes} if maximum_bytes is not None else {}
        response = self.request(method, path, token, json=body, **options)
        if response.status_code == 404 and missing_ok:
            return None
        self.check(response, settings=self.settings)
        try:
            value = response.json()
        except ValueError:
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "GitHub 响应格式无效") from None
        if not isinstance(value, (dict, list)):
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "GitHub 响应格式无效")
        return value

    @staticmethod
    def check(response, *, settings: Settings | None = None):
        status = response.status_code
        if 200 <= status < 300:
            return
        if status == 429 or (
            status == 403
            and (
                response.headers.get("x-ratelimit-remaining") == "0"
                or response.headers.get("retry-after")
            )
        ):
            import time
            from email.utils import parsedate_to_datetime

            settings = settings if settings is not None else Settings()
            delay = settings.github_rate_limit_default_retry_seconds
            raw = response.headers.get("retry-after")
            try:
                if raw:
                    delay = (
                        int(raw)
                        if raw.isdigit()
                        else int(parsedate_to_datetime(raw).timestamp() - time.time())
                    )
                elif response.headers.get("x-ratelimit-reset"):
                    delay = int(response.headers["x-ratelimit-reset"]) - int(time.time())
            except (TypeError, ValueError, OverflowError):
                delay = settings.github_rate_limit_default_retry_seconds
            raise DomainError(
                "RATE_LIMITED",
                429,
                "GitHub 请求限流，等待后重试",
                retryable=True,
                retry_after=max(1, min(delay, settings.github_rate_limit_max_retry_seconds)),
            )
        if status == 401:
            raise DomainError("CREDENTIAL_REVOKED", 409, "GitHub 授权失效，请重新连接")
        if status in (403, 404):
            raise DomainError("CAPABILITY_MISSING", 409, "GitHub 资源不可访问或授权能力不足")
        if status in (409, 422):
            raise DomainError("REPOSITORY_CONFLICT", 409, "仓库已存在或 GitHub 拒绝此变更")
        if status >= 500:
            raise DomainError("GITHUB_UNAVAILABLE", 503, "GitHub 暂不可用", retryable=True)
        raise DomainError("GITHUB_RESPONSE_INVALID", 502, "GitHub 返回了未预期的响应")

    def pages(self, path, token, *, field=None):
        items = []
        for page in range(1, self.settings.github_max_pages + 1):
            separator = "&" if "?" in path else "?"
            result = self.json(
                "GET",
                f"{path}{separator}per_page={self.settings.github_per_page}&page={page}",
                token,
            )
            chunk = result[field] if field else result
            if not isinstance(chunk, list):
                raise DomainError("GITHUB_RESPONSE_INVALID", 502, "GitHub 分页格式无效")
            items.extend(chunk)
            if len(chunk) < self.settings.github_per_page:
                return items
        raise DomainError("CAPABILITY_MISSING", 409, "GitHub 分页超出受控处理范围")

    def installation_token(self, settings, repo_id=None):
        import time

        now = int(time.time())
        try:
            key = settings.github_private_key_file.read_bytes()
            token = jwt.encode(
                {
                    "iat": now - settings.github_jwt_skew_seconds,
                    "exp": now + settings.github_jwt_ttl_seconds,
                    "iss": str(settings.github_app_id),
                },
                key,
                algorithm="RS256",
            )
        except (OSError, ValueError, TypeError, jwt.PyJWTError):
            raise DomainError("GITHUB_CONFIG_INVALID", 409, "GitHub App 签名配置不可用") from None
        return token

    def create_installation_token(
        self, installation_id, app_token, repo_id=None, *, permissions=None
    ):
        body = {"repository_ids": [repo_id]} if repo_id else {}
        if permissions is not None:
            body["permissions"] = permissions
        result = self.json(
            "POST", f"/app/installations/{installation_id}/access_tokens", app_token, body=body
        )
        if not isinstance(result.get("token"), str) or not result["token"]:
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "GitHub 未返回安装令牌")
        return result

    def preflight(self, user_token, app_token, installation_id, owner):
        user = self.json("GET", "/user", user_token)
        installation = self.json("GET", f"/app/installations/{installation_id}", app_token)
        visible = self.pages("/user/installations", user_token, field="installations")
        account = installation.get("account", {})
        permissions = installation.get("permissions", {})
        missing = [
            name for name, level in REQUIRED_PERMISSIONS.items() if permissions.get(name) != level
        ]
        if account.get("login", "").casefold() != owner.casefold():
            missing.append("installation_owner")
        if installation.get("suspended_at"):
            missing.append("installation_suspended")
        if installation_id not in {item["id"] for item in visible}:
            missing.append("user_installation_access")
        owner_type = account.get("type", "Unknown")
        if owner_type == "User" and user.get("login", "").casefold() != owner.casefold():
            missing.append("repository_creation_owner")
        if owner_type == "Organization":
            membership = self.json(
                "GET", f"/user/memberships/orgs/{owner}", user_token, missing_ok=True
            )
            if not membership or membership.get("state") != "active":
                missing.append("organization_membership")
        if owner_type not in ("User", "Organization"):
            missing.append("owner_type")
        return {
            "ready": not missing,
            "owner": owner,
            "owner_type": owner_type,
            "missing": missing,
            "checked_at": int(datetime.now().timestamp()),
            "permissions": permissions,
        }

    def get_repository(self, owner, name, token):
        return self.json("GET", f"/repos/{owner}/{name}", token, missing_ok=True)

    def create_repository(
        self, owner, name, owner_type, operation_id, token, *, initialize=False, private=True
    ):
        endpoint = "/user/repos" if owner_type == "User" else f"/orgs/{owner}/repos"
        return self.json(
            "POST",
            endpoint,
            token,
            body={
                "name": name,
                "private": private,
                "auto_init": initialize,
                "description": f"L10nFlow operation:{operation_id}",
                "has_issues": True,
                "has_projects": False,
                "has_wiki": False,
            },
        )

    def verify_repository(
        self,
        owner,
        name,
        repo_id,
        installation_id,
        app_token,
        *,
        permissions=None,
        allow_public=False,
    ):
        if permissions is None:
            issued = self.create_installation_token(installation_id, app_token, repo_id)
        else:
            issued = self.create_installation_token(
                installation_id, app_token, repo_id, permissions=permissions
            )
        token = issued["token"]
        repository = self.get_repository(owner, name, token)
        # The issued token's permissions are the ceiling for this token.  Only
        # fall back to the repository's push flag when GitHub omitted the
        # contents field entirely; an explicit contents:read must not be
        # overridden by a stale or misleading repository permissions object.
        issued_permissions = issued.get("permissions") or {}
        if permissions is not None:
            authorized = isinstance(issued_permissions, dict) and all(
                issued_permissions.get(name) == level for name, level in permissions.items()
            )
        elif "contents" in issued_permissions:
            authorized = issued_permissions.get("contents") == "write"
        else:
            authorized = bool(repository and repository.get("permissions", {}).get("push"))
        if (
            not repository
            or repository.get("id") != repo_id
            or not (
                repository.get("private") is True
                or (allow_public and repository.get("visibility") == "public")
            )
            or repository.get("full_name", "").casefold() != f"{owner}/{name}".casefold()
            or not authorized
        ):
            raise DomainError("CAPABILITY_MISSING", 409, "新仓库 ID、私有性或安装授权尚未核验通过")
        return token
