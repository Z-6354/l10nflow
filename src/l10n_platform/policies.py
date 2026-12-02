"""Validated, deployment-owned localization and release rules."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from l10n_platform.builtin_resources import config_override, load_json, load_yaml

LOCALE_PATTERN = r"^[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*$"
ARCH_PATTERN = r"^[A-Za-z0-9_-]+$"
Locale = Annotated[str, Field(pattern=LOCALE_PATTERN, max_length=63)]
Architecture = Annotated[str, Field(pattern=ARCH_PATTERN, max_length=32)]
Platform = Literal["windows", "linux", "web", "android"]
SafePath = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*$", max_length=512
    ),
]
TemplateId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$", max_length=64)]
TemplateVersion = Annotated[str, Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$", max_length=32)]
PositiveInt = Annotated[int, Field(gt=0)]


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TemplateDefaults(Rules):
    id: TemplateId
    version: TemplateVersion


class CatalogRules(Rules):
    source_locales: list[str]
    directories: list[SafePath]
    max_bytes: PositiveInt
    max_catalogs: PositiveInt
    max_units: PositiveInt
    max_depth: int = Field(ge=1, le=64)


class IcuRules(Rules):
    max_depth: int = Field(ge=1, le=64)
    literal_percent_suffixes: list[Annotated[str, Field(pattern=r"^[A-Za-z]+$")]]


class T3Rules(Rules):
    locale: Locale
    catalogs: dict[SafePath, SafePath]
    contexts: dict[SafePath, str]
    platform_catalogs: dict[Platform, list[SafePath]]
    windows_packager: SafePath
    current_windows_packager_policy: str
    windows_packager_policies: dict[
        str, dict[Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")], tuple[PositiveInt, PositiveInt]]
    ]

    @model_validator(mode="after")
    def consistent_mappings(self):
        targets = set(self.catalogs.values())
        if (
            self.current_windows_packager_policy not in self.windows_packager_policies
            or self.contexts.keys() != self.catalogs.keys()
            or len(targets) != len(self.catalogs)
            or targets.intersection(self.catalogs)
            or self.windows_packager in targets
            or any(Path(path).suffix != ".json" for path in (*self.catalogs, *targets))
            or any(set(paths) - self.catalogs.keys() for paths in self.platform_catalogs.values())
        ):
            raise ValueError("Inconsistent T3 catalog or packager rules")
        return self


class LocalizationRules(Rules):
    default_locale: Locale
    locale_names: dict[Locale, str]
    locale_display_names: dict[Locale, str]
    default_template: TemplateDefaults
    generic_catalog: CatalogRules
    writeback_directory: SafePath
    icu: IcuRules


ReleaseSeries = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", max_length=20)]


class PlatformReleaseRules(Rules):
    channel_arch: Architecture
    version_series: ReleaseSeries | None = None
    cloud_asset: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", max_length=100)]
    artifact_kind: Literal["installer", "web_bundle"]


class ScheduleDefaults(Rules):
    discover_interval_seconds: int = Field(ge=60, le=86400)
    lease_seconds: int = Field(ge=30, le=3600)
    heartbeat_seconds: int = Field(ge=5, le=1200)

    @model_validator(mode="after")
    def heartbeat_within_lease(self):
        if self.heartbeat_seconds * 3 > self.lease_seconds:
            raise ValueError("heartbeat must not exceed one third of lease")
        return self


class ReleaseRules(Rules):
    schedule: ScheduleDefaults
    version_series: ReleaseSeries
    platforms: dict[Platform, PlatformReleaseRules]

    @model_validator(mode="after")
    def unique_release_assets(self):
        if len({entry.cloud_asset.casefold() for entry in self.platforms.values()}) != len(
            self.platforms
        ):
            raise ValueError("Cloud release asset names must be unique")
        return self


LOCALIZATION = LocalizationRules.model_validate(
    load_yaml("config/localization.yaml", config_override("LOCALIZATION_CONFIG"))
)
T3 = T3Rules.model_validate(
    load_json("config/t3code_catalogs.json", config_override("T3CODE_CATALOGS"))
)
RELEASE = ReleaseRules.model_validate(
    load_yaml("config/release_rules.yaml", config_override("RELEASE_RULES"))
)


def locale_name(locale: str, *, native: bool = False) -> str:
    names = LOCALIZATION.locale_display_names if native else LOCALIZATION.locale_names
    return names.get(locale, locale)


def resolve_channel_arch(settings, platform: str) -> str | None:
    """Resolve channel architecture, honoring explicit toolchain or release-policy overrides."""
    platform_rules = RELEASE.platforms.get(platform)
    policy_arch = platform_rules.channel_arch if platform_rules is not None else None
    toolchains = getattr(settings, "toolchains", None)
    if toolchains is None:
        return policy_arch
    from l10n_platform.toolchains import build_arches, default_toolchains

    toolchain_arch = build_arches(toolchains).get(platform)
    default_arch = build_arches(default_toolchains()).get(platform)
    if toolchain_arch and toolchain_arch != default_arch:
        return toolchain_arch
    return policy_arch or toolchain_arch
