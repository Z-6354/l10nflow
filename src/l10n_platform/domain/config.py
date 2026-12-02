import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import (
    LOCALIZATION,
    RELEASE,
    Locale,
    ScheduleDefaults,
    TemplateId,
    TemplateVersion,
)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TranslationConfig(Contract):
    max_items: int = Field(default=40, ge=1, le=200)
    max_input_tokens: int = Field(default=8192, ge=128, le=2000000)
    max_output_tokens: int = Field(default=8192, ge=128, le=2000000)
    concurrency: int = Field(default=8, ge=1, le=16)
    quality_attempts: int = Field(default=3, ge=1, le=3)
    locale: Locale = LOCALIZATION.default_locale


class NetworkRoute(Contract):
    mode: Literal["proxy_required", "direct"] = "proxy_required"
    profile_refs: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=20
    )

    @model_validator(mode="after")
    def required_profiles(self):
        if self.mode == "proxy_required" and not self.profile_refs:
            raise ValueError("proxy_required needs an approved profile")
        return self


class NetworkConfig(Contract):
    github: NetworkRoute
    models: NetworkRoute
    build_deps: NetworkRoute


class ScheduleConfig(Contract, ScheduleDefaults):
    enabled: bool = False
    build_execution: Literal["cloud", "local"] = "cloud"
    release_publish_mode: Literal["automatic", "manual"] = "automatic"
    release_retention_count: int | None = Field(default=None, ge=0, le=1000)
    localization_pool_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    discover_interval_seconds: int = Field(
        default=RELEASE.schedule.discover_interval_seconds, ge=60, le=86400
    )
    lease_seconds: int = Field(default=RELEASE.schedule.lease_seconds, ge=30, le=3600)
    heartbeat_seconds: int = Field(
        default=RELEASE.schedule.heartbeat_seconds,
        ge=5,
        le=1200,
        description="Must not exceed one third of lease_seconds.",
    )


class TemplateConfig(Contract):
    id: TemplateId = LOCALIZATION.default_template.id
    version: TemplateVersion = LOCALIZATION.default_template.version


CONFIG_TYPES = {
    "translation": TranslationConfig,
    "network": NetworkConfig,
    "schedule": ScheduleConfig,
    "template": TemplateConfig,
}
ConfigKind = Literal["translation", "network", "schedule", "template"]


class ConfigInput(Contract):
    kind: ConfigKind
    schema_version: Literal[1]
    content: dict


class ConfigRevisionInput(Contract):
    schema_version: Literal[1]
    content: dict


class ConfigImport(ConfigInput):
    project_id: str | None = None
    # Export provenance is accepted for round trips; it never controls the new revision.
    id: str | None = None
    revision: int | None = None
    digest: str | None = None
    created_at: int | None = None


SENSITIVE_KEY = re.compile(
    r"(?:password|secret|api[_-]?key|authorization|access[_-]?token|private[_-]?key)", re.I
)
SECRET_VALUE = re.compile(
    r"(?:-----BEGIN (?:\w+ )?PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{20,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}|\bsk-[A-Za-z0-9_-]{20,})"
)


def reject_secrets(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if SENSITIVE_KEY.search(key) and not key.endswith("_ref"):
                raise DomainError("SECRET_DETECTED", 422, "配置不能包含明文凭据")
            reject_secrets(item)
    elif isinstance(value, list):
        for item in value:
            reject_secrets(item)
    elif isinstance(value, str) and SECRET_VALUE.search(value):
        raise DomainError("SECRET_DETECTED", 422, "配置不能包含明文凭据")


def canonical_json(value) -> str:
    # Internal configuration digest only; signed manifests use RFC8785 in M3.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def validate_config(kind: ConfigKind, content: dict) -> dict:
    reject_secrets(content)
    return CONFIG_TYPES[kind].model_validate(content).model_dump()
