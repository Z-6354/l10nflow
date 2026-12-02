"""Validated inputs for build workflows and scripts."""

import os
from functools import cache
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from l10n_platform.package_data import read_data

_SHA1 = Annotated[str, Field(pattern=r"\A[0-9a-f]{40}\z")]
_SHA256 = Annotated[str, Field(pattern=r"\A[0-9a-f]{64}\z")]
_VERSION = Annotated[str, Field(pattern=r"\A[0-9]+(?:\.[0-9]+){0,3}\z")]
_LABEL = Annotated[str, Field(pattern=r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\z")]
_TIMEOUT = Annotated[int, Field(ge=1, le=360)]


class Toolchains(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    checkout_sha: _SHA1
    setup_node_sha: _SHA1
    upload_artifact_sha: _SHA1
    setup_java_ref: Literal["v4"] | _SHA1
    windows_runner: _LABEL
    hosted_runner: _LABEL
    snapshot_runner: _LABEL
    windows_timeout_minutes: _TIMEOUT
    hosted_timeout_minutes: _TIMEOUT
    android_timeout_minutes: _TIMEOUT
    snapshot_timeout_minutes: _TIMEOUT
    windows_node: _VERSION
    hosted_node: _VERSION
    pnpm_version: _VERSION
    java_distribution: _LABEL
    java_major: Annotated[str, Field(pattern=r"\A[0-9]{1,2}\z")]
    android_platform: Annotated[str, Field(pattern=r"\Aandroid-[0-9]+(?:\.[0-9]+)?\z")]
    android_build_tools: _VERSION
    android_ndk: _VERSION
    android_cmake: _VERSION
    tink_version: _VERSION
    # The desktop artifact validators support x64 only. Web bundles have no native ABI.
    windows_arch: Literal["x64"]
    linux_arch: Literal["x64"]
    web_arch: Literal["any"]
    android_arch: Literal["arm64-v8a", "armeabi-v7a", "x86", "x86_64"]
    android_sdk_path: Annotated[str, Field(pattern=r"\A(?:/[A-Za-z0-9_-]+)+\z")]
    android_node_heap_mb: Annotated[int, Field(gt=0)]
    gradle_workers: Annotated[int, Field(gt=0)]
    probe_timeout_seconds: Annotated[int, Field(gt=0)]
    upload_retries: Annotated[int, Field(ge=0)]
    download_timeout_seconds: Annotated[int, Field(gt=0)]
    download_retries: Annotated[int, Field(ge=0)]
    android_cli_build: Annotated[str, Field(pattern=r"\A[0-9]+\z")]
    android_cli_version: _VERSION
    android_cli_sha1: _SHA1
    kaggle_node: _VERSION
    kaggle_node_arch: Literal["linux-x64", "linux-arm64"]
    kaggle_node_sha256: _SHA256
    gradle_version: _VERSION
    gradle_sha256: _SHA256


def _load_yaml(contents: str, source: str) -> dict:
    try:
        values = yaml.safe_load(contents)
    except yaml.YAMLError:
        raise ValueError(f"Invalid YAML in toolchain configuration: {source}") from None
    if not isinstance(values, dict):
        raise ValueError(f"Toolchain configuration must be a mapping: {source}")
    return values


@cache
def default_toolchains() -> Toolchains:
    source = "config/toolchains.yaml"
    return Toolchains.model_validate(_load_yaml(read_data("_toolchains.yaml", source), source))


def toolchain_settings_source() -> dict:
    defaults = default_toolchains().model_dump()
    override = os.getenv("L10NFLOW_TOOLCHAINS_CONFIG")
    if override is None:
        return {"toolchains": defaults}
    path = Path(override).expanduser()
    try:
        contents = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError(f"Cannot read toolchain configuration: {path}") from None
    return {"toolchains": defaults | _load_yaml(contents, str(path))}


def build_arches(toolchains: Toolchains) -> dict[str, str]:
    return {
        "windows": toolchains.windows_arch,
        "linux": toolchains.linux_arch,
        "web": toolchains.web_arch,
        "android": toolchains.android_arch,
    }
