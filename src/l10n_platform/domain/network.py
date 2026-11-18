from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator

from l10n_platform.domain.config import Contract


class ProxyAuth(Contract):
    username: SecretStr = Field(min_length=1, max_length=256)
    password: SecretStr = Field(min_length=1, max_length=1024)


class NetworkProfileInput(Contract):
    name: str = Field(min_length=1, max_length=80)
    type: Literal["http_connect", "socks5"]
    endpoint: str = Field(min_length=1, max_length=512)
    remote_dns: Literal[True] = True
    tls_verify: Literal[True] = True
    timeout_seconds: int = Field(default=20, ge=5, le=120)
    auth: ProxyAuth | None = None

    @model_validator(mode="after")
    def validate_endpoint(self):
        url = urlsplit(self.endpoint)
        allowed = ("http", "https") if self.type == "http_connect" else ("socks5h",)
        if (
            url.scheme not in allowed
            or not url.hostname
            or url.port is None
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            raise ValueError("proxy endpoint requires a host and port without credentials or path")
        if any(c.isspace() or ord(c) < 32 for c in self.endpoint):
            raise ValueError("invalid proxy endpoint")
        return self


class NetworkProfileView(Contract):
    id: str
    name: str
    revision: int
    ref: str
    type: str
    endpoint: str
    remote_dns: bool
    tls_verify: bool
    timeout_seconds: int
    enabled: bool
    authenticated: bool
    health: str
    last_code: str | None
    last_probe_at: int | None


class ProbeView(Contract):
    state: str
    code: str | None
    checked_at: int
    checks: dict[str, bool]


class GithubAuthorizeInput(Contract):
    installation_id: int = Field(gt=0)


class GithubAuthorizeView(Contract):
    url: str
    expires_at: int


class GithubStatusView(Contract):
    configured: bool
    missing: list[str]
    callback_url: str | None
    secrets_ready: bool


class GithubConnectionView(Contract):
    id: str
    login: str
    owner: str
    installation_id: int
    enabled: bool
    capabilities: dict
    expires_at: int | None


class PreflightInput(Contract):
    owner: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")


class PreflightView(Contract):
    ready: bool
    owner: str
    owner_type: str
    missing: list[str]
    checked_at: int
    permissions: dict


class RepositorySetupInput(Contract):
    connection_id: str = Field(min_length=1, max_length=36)
