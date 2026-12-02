"""Load operator-owned defaults from a wheel or the source tree, independent of cwd."""

import json
import os
from importlib.resources import files
from pathlib import Path

import yaml


def resource_path(relative: str):
    packaged = files("l10n_platform").joinpath(*relative.split("/"))
    if packaged.is_file() or packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parents[2] / relative


def load_yaml(relative: str, override: Path | None = None):
    path = override if override is not None else resource_path(relative)
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise ValueError(f"Cannot load configuration: {path}") from error


def config_override(name: str) -> Path | None:
    value = os.getenv(f"L10NFLOW_{name}")
    return Path(value).expanduser() if value else None


def load_json(relative: str, override: Path | None = None):
    path = override if override is not None else resource_path(relative)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError(f"Cannot load configuration: {path}") from error
