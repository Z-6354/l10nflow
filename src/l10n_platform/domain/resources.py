from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator

from l10n_platform.domain.config import Contract


class ProviderInput(Contract):
    name: str = Field(min_length=1, max_length=80)
    protocol: Literal["openai_chat", "openai_responses", "deepseek_chat", "openai_compatible"]
    endpoint: str = Field(min_length=8, max_length=512)
    network_profile_ref: str | None = Field(default=None, max_length=128)
    timeout_seconds: int = Field(default=180, ge=10, le=600)

    @field_validator("endpoint")
    @classmethod
    def https_endpoint(cls, value):
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.port not in (None, 443)
        ):
            raise ValueError("provider endpoint must be an https base URL without credentials")
        return value.rstrip("/")


class ProviderView(Contract):
    id: str
    name: str
    protocol: str
    endpoint: str
    network_profile_ref: str | None
    timeout_seconds: int


class ModelInput(Contract):
    provider_id: str = Field(min_length=1, max_length=36)
    label: str = Field(min_length=1, max_length=80)
    api_model_id: str = Field(min_length=1, max_length=200)
    context_tokens: int = Field(ge=512, le=2000000)
    max_output_tokens: int = Field(ge=64, le=200000)
    capabilities: dict = Field(default_factory=dict)

    @field_validator("capabilities")
    @classmethod
    def known_capabilities(cls, value):
        allowed = {"structured_output", "json_mode"}
        if set(value) - allowed or any(not isinstance(v, bool) for v in value.values()):
            raise ValueError("unknown capability")
        return value


class ModelView(Contract):
    id: str
    provider_id: str
    label: str
    api_model_id: str
    context_tokens: int
    max_output_tokens: int
    capabilities: dict


class AccountInput(Contract):
    provider_id: str = Field(min_length=1, max_length=36)
    label: str = Field(min_length=1, max_length=80)
    quota_group: str = Field(min_length=1, max_length=80)


class AccountView(Contract):
    id: str
    provider_id: str
    label: str
    quota_group: str
    status: str


class CredentialInput(Contract):
    account_id: str = Field(min_length=1, max_length=36)
    secret: SecretStr = Field(min_length=8, max_length=4096)
    priority: int = Field(ge=1, le=100)


class CredentialView(Contract):
    id: str
    account_id: str
    priority: int
    enabled: bool
    fingerprint: str


class PoolRoute(Contract):
    priority: int = Field(ge=1, le=1000)
    model_ref: str = Field(min_length=1, max_length=36)
    account_refs: list[str] = Field(min_length=1, max_length=20)


class ResourcePoolInput(Contract):
    name: str = Field(min_length=1, max_length=80)
    project_id: str | None = Field(default=None, max_length=36)
    routes: list[PoolRoute] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def unique_priorities(self):
        if len({route.priority for route in self.routes}) != len(self.routes):
            raise ValueError("route priorities must be unique")
        return self


class ResourcePoolRevisionInput(Contract):
    name: str = Field(min_length=1, max_length=80)
    routes: list[PoolRoute] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def unique_priorities(self):
        if len({route.priority for route in self.routes}) != len(self.routes):
            raise ValueError("route priorities must be unique")
        return self


class ResourcePoolView(Contract):
    id: str
    name: str
    project_id: str | None
    revision: int
    routes: list[PoolRoute]


class HealthView(Contract):
    resource_key: str
    scope_type: str
    scope_id: str
    state: str
    cooldown_until: int
    reason: str | None
    updated_at: int
