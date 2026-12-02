from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

import l10n_platform.settings as settings_module
from l10n_platform.settings import Settings


def test_repository_yaml_defaults_are_complete_and_work_outside_checkout(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "config/runtime.yaml"
    defaults = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert defaults.keys() == Settings.model_fields.keys()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("L10NFLOW_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("L10NFLOW_MODEL_QUOTA_GROUP_CONCURRENCY", raising=False)
    settings = Settings(_env_file=None)
    assert settings.model_quota_group_concurrency == defaults["model_quota_group_concurrency"]
    assert settings.master_key_file == Path(defaults["master_key_file"]).expanduser()


def test_runtime_settings_precedence(tmp_path, monkeypatch):
    path = tmp_path / "override.yaml"
    path.write_text(
        "model_quota_group_concurrency: 12\nmodel_project_concurrency: 0\nllm_temperature: 0.5\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("L10NFLOW_RUNTIME_CONFIG", path.name)
    monkeypatch.delenv("L10NFLOW_MODEL_QUOTA_GROUP_CONCURRENCY", raising=False)
    monkeypatch.delenv("L10NFLOW_MODEL_PROJECT_CONCURRENCY", raising=False)
    monkeypatch.delenv("L10NFLOW_LLM_TEMPERATURE", raising=False)
    monkeypatch.delenv("L10NFLOW_TOKEN_ESTIMATOR_CHARS_PER_TOKEN", raising=False)
    assert Settings(_env_file=None).model_quota_group_concurrency == 12
    monkeypatch.setenv("L10NFLOW_MODEL_QUOTA_GROUP_CONCURRENCY", "10")
    assert Settings(_env_file=None).model_quota_group_concurrency == 10
    settings = Settings(model_quota_group_concurrency=16, _env_file=None)
    assert settings.model_quota_group_concurrency == 16
    assert settings.model_project_concurrency == 0
    assert settings.llm_temperature == 0.5
    assert settings.token_estimator_chars_per_token == 3


def test_missing_default_yaml_uses_code_defaults(tmp_path, monkeypatch):
    module_path = tmp_path / "src/l10n_platform/settings.py"
    monkeypatch.setattr(settings_module, "__file__", str(module_path))
    monkeypatch.delenv("L10NFLOW_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("L10NFLOW_MODEL_QUOTA_GROUP_CONCURRENCY", raising=False)
    assert Settings(_env_file=None).model_quota_group_concurrency == 8


@pytest.mark.parametrize(
    ("contents", "error", "message"),
    [
        (None, ValueError, "file not found"),
        ("[unclosed", ValueError, "Invalid YAML"),
        ("[1, 2]", ValueError, "must be a mapping"),
        ("unused_field: 1", ValueError, "Unknown runtime configuration keys"),
        ("model_project_concurrency: -1", ValidationError, "model_project_concurrency"),
        (
            "model_slot_poll_interval_seconds: 0",
            ValidationError,
            "model_slot_poll_interval_seconds",
        ),
    ],
)
def test_invalid_explicit_runtime_config_fails_at_startup(
    tmp_path, monkeypatch, contents, error, message
):
    path = tmp_path / "override.yaml"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("L10NFLOW_RUNTIME_CONFIG", str(path))
    monkeypatch.delenv("L10NFLOW_MODEL_PROJECT_CONCURRENCY", raising=False)
    monkeypatch.delenv("L10NFLOW_MODEL_SLOT_POLL_INTERVAL_SECONDS", raising=False)
    with pytest.raises(error, match=message):
        Settings(_env_file=None)
